"""
dashboard/passkey.py — provar que foi a pessoa, e não só o celular.

Um celular pareado conversa com o JARVIS; confirmar que o PC desligue ou que um
código rode pede mais. Aqui o aparelho assina um desafio com uma chave que só sai
do chip dele depois da digital, do rosto ou do PIN (WebAuthn). O PC guarda a chave
pública e confere a assinatura. Um token de sessão roubado não basta.

Só funciona pelo endereço HTTPS do Tailscale: a chave fica presa a ele.
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import time
from urllib.parse import urlsplit

_CHALLENGE_SECONDS = 120
_USER_PRESENT, _USER_VERIFIED = 0x01, 0x04


def b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def unb64(text) -> bytes:
    text = str(text)
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


class Challenges:
    """Um desafio por aparelho e finalidade, de uso único."""

    def __init__(self):
        self._open: dict[tuple[str, str], tuple[str, float]] = {}

    def new(self, device: str, purpose: str) -> str:
        now = time.monotonic()
        self._open = {k: v for k, v in self._open.items() if v[1] > now}
        challenge = b64(secrets.token_bytes(32))
        self._open[(device, purpose)] = (challenge, now + _CHALLENGE_SECONDS)
        return challenge

    def take(self, device: str, purpose: str) -> str:
        challenge, until = self._open.pop((device, purpose), ("", 0.0))
        return challenge if until > time.monotonic() else ""


def _check(client_data: bytes, auth_data: bytes, kind: str, challenge: str, origin: str) -> str:
    """'' se a resposta é deste desafio, deste endereço e com a pessoa presente."""
    try:
        data = json.loads(client_data)
    except ValueError:
        return "resposta ilegível"
    if not isinstance(data, dict) or data.get("type") != kind:
        return "tipo de resposta errado"
    if not challenge or not secrets.compare_digest(str(data.get("challenge", "")), challenge):
        return "desafio vencido ou trocado"
    if not origin or data.get("origin") != origin:
        return "veio de outro endereço"
    if len(auth_data) < 37:
        return "resposta incompleta"
    host = urlsplit(origin).hostname or ""
    if auth_data[:32] != hashlib.sha256(host.encode()).digest():
        return "a chave é de outro endereço"
    if auth_data[32] & (_USER_PRESENT | _USER_VERIFIED) != _USER_PRESENT | _USER_VERIFIED:
        return "o aparelho não conferiu a digital nem o PIN"
    return ""


def _load(public_key: bytes):
    """A chave, se for de um tipo que sabemos conferir."""
    from cryptography.hazmat.primitives.asymmetric import ec, rsa
    from cryptography.hazmat.primitives.serialization import load_der_public_key

    key = load_der_public_key(public_key)
    if isinstance(key, ec.EllipticCurvePublicKey) and isinstance(key.curve, ec.SECP256R1):
        return key
    if isinstance(key, rsa.RSAPublicKey) and key.key_size >= 2048:
        return key
    raise ValueError("tipo de chave não aceito")


def register(body: dict, challenge: str, origin: str) -> tuple[dict | None, str]:
    """({"id", "key"}, "") para guardar, ou (None, motivo)."""
    try:
        why = _check(unb64(body["clientDataJSON"]), unb64(body["authenticatorData"]),
                     "webauthn.create", challenge, origin)
        if why:
            return None, why
        raw = unb64(body["publicKey"])
        _load(raw)
        credential = str(body["id"])
        if not 1 <= len(credential) <= 1400:
            return None, "identificação inválida"
        return {"id": credential, "key": b64(raw)}, ""
    except (KeyError, TypeError, ValueError) as e:
        return None, f"chave recusada ({type(e).__name__})"


def verify(passkey: dict | None, body: dict, challenge: str, origin: str) -> str:
    """'' se a assinatura confere; senão, o motivo."""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec, padding

    if not passkey:
        return "este celular ainda não pode confirmar ações"
    try:
        if str(body["id"]) != passkey["id"]:
            return "é a chave de outro aparelho"
        client, auth = unb64(body["clientDataJSON"]), unb64(body["authenticatorData"])
        why = _check(client, auth, "webauthn.get", challenge, origin)
        if why:
            return why
        key = _load(unb64(passkey["key"]))
        signed, signature = auth + hashlib.sha256(client).digest(), unb64(body["signature"])
        if isinstance(key, ec.EllipticCurvePublicKey):
            key.verify(signature, signed, ec.ECDSA(hashes.SHA256()))
        else:
            key.verify(signature, signed, padding.PKCS1v15(), hashes.SHA256())
        return ""
    except InvalidSignature:
        return "a assinatura não confere"
    except (KeyError, TypeError, ValueError) as e:
        return f"resposta inválida ({type(e).__name__})"
