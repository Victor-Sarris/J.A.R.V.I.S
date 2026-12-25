"""
dashboard/phones.py — os celulares pareados e as notificações para eles.

O QUE FICA NO DISCO
    config/phone_devices.json guarda, por celular, o HASH do token de pareamento
    (o token em si fica só no aparelho), o nome, o endereço de push e a chave
    pública com que ele confirma ações (dashboard/passkey.py). Mais a chave que assina as notificações. É o que deixa o celular reconectar depois
    de reiniciar o JARVIS. O arquivo está no .gitignore.

    Só vai para o disco quem pareou por HTTPS. No Wi-Fi sem HTTPS o token passa
    em claro pela rede, e um token que vale para sempre não pode ser copiado por
    quem estiver escutando — esses valem até o JARVIS fechar, como antes.

COMO A NOTIFICAÇÃO CHEGA COM O APP FECHADO
    Web Push: o PC entrega a mensagem ao serviço do navegador (Google, Apple,
    Mozilla) e ele acorda o celular. A mensagem sai daqui cifrada com a chave do
    aparelho (RFC 8291), então o serviço sabe que houve uma, não o que ela diz.
"""

from __future__ import annotations

import base64
import hashlib
import ipaddress
import json
import os
import secrets
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

_MAX_IDLE = 90 * 86_400  # um celular parado há 90 dias precisa parear de novo
_MAX_DEVICES = 20


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


# ─────────────────────────────────────────────────────────────────────────────
#  Web Push
# ─────────────────────────────────────────────────────────────────────────────


def clean_subscription(data) -> dict | None:
    """A inscrição de push, só com o que interessa, ou None se não presta."""
    try:
        endpoint = str(data["endpoint"])
        p256dh, auth = str(data["keys"]["p256dh"]), str(data["keys"]["auth"])
        url = urlsplit(endpoint)
        if url.scheme != "https" or not url.hostname or len(endpoint) > 2048:
            return None
        if "." not in url.hostname or url.hostname.endswith((".local", ".localhost")):
            return None
        try:
            ipaddress.ip_address(url.hostname)
            return None  # serviço de push tem nome; IP seria alguém da rede
        except ValueError:
            pass
        if len(_unb64(p256dh)) != 65 or len(_unb64(auth)) != 16:
            return None
    except (KeyError, TypeError, ValueError):
        return None
    return {"endpoint": endpoint, "keys": {"p256dh": p256dh, "auth": auth}}


def encrypt(message: bytes, p256dh: bytes, auth: bytes, salt=None, private=None) -> bytes:
    """Corpo `aes128gcm` de uma mensagem de push (RFC 8291 + RFC 8188)."""
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    def _hkdf(salt: bytes, secret: bytes, info: bytes, size: int) -> bytes:
        return HKDF(hashes.SHA256(), size, salt, info).derive(secret)

    salt = salt or os.urandom(16)
    private = private or ec.generate_private_key(ec.SECP256R1())
    public = private.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )
    peer = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), p256dh)
    shared = private.exchange(ec.ECDH(), peer)
    secret = _hkdf(auth, shared, b"WebPush: info\0" + p256dh + public, 32)
    key = _hkdf(salt, secret, b"Content-Encoding: aes128gcm\0", 16)
    nonce = _hkdf(salt, secret, b"Content-Encoding: nonce\0", 12)
    sealed = AESGCM(key).encrypt(nonce, message + b"\x02", None)
    return salt + (4096).to_bytes(4, "big") + bytes([len(public)]) + public + sealed


def _vapid_header(private_pem: str, endpoint: str, contact: str) -> str:
    """Assina quem está mandando; o serviço de push recusa sem isso."""
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

    key = serialization.load_pem_private_key(private_pem.encode(), None)
    url = urlsplit(endpoint)
    claims = {
        "aud": f"{url.scheme}://{url.netloc}",
        "exp": int(time.time()) + 12 * 3600,
        "sub": contact,
    }
    parts = [{"typ": "JWT", "alg": "ES256"}, claims]
    signed = ".".join(_b64(json.dumps(p, separators=(",", ":")).encode()) for p in parts)
    r, s = decode_dss_signature(key.sign(signed.encode(), ec.ECDSA(hashes.SHA256())))
    token = f"{signed}.{_b64(r.to_bytes(32, 'big') + s.to_bytes(32, 'big'))}"
    return f"vapid t={token}, k={_public_key(private_pem)}"


def _new_private_key() -> str:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    return (
        ec.generate_private_key(ec.SECP256R1())
        .private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        .decode()
    )


def _public_key(private_pem: str) -> str:
    from cryptography.hazmat.primitives import serialization

    key = serialization.load_pem_private_key(private_pem.encode(), None)
    return _b64(
        key.public_key().public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
        )
    )


# ─────────────────────────────────────────────────────────────────────────────
#  Aparelhos
# ─────────────────────────────────────────────────────────────────────────────


def device_name(user_agent: str) -> str:
    """Nome curto. Nunca o user-agent em si: isto chega ao modelo."""
    ua = user_agent.lower()
    for mark, name in (
        ("iphone", "iPhone"),
        ("ipad", "iPad"),
        ("android", "Android"),
        ("windows", "Windows"),
        ("macintosh", "Mac"),
        ("linux", "Linux"),
    ):
        if mark in ua:
            return name
    return "Celular"


class PhoneBook:
    def __init__(self, path: Path):
        self._path = path
        self._lock = threading.RLock()
        self._vapid = ""
        # hash do token -> {name, created, seen, keep, push, passkey}
        self._devices: dict[str, dict] = {}
        self._load()

    # ── disco ────────────────────────────────────────────────────────────────

    def _load(self) -> None:
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
            now = time.time()
            for entry in data["devices"]:
                if now - float(entry["seen"]) < _MAX_IDLE:
                    self._devices[str(entry["id"])] = {
                        "name": str(entry["name"]),
                        "created": float(entry["created"]),
                        "seen": float(entry["seen"]),
                        "keep": True,
                        "push": clean_subscription(entry.get("push")),
                        "passkey": entry.get("passkey") or None,
                    }
            self._vapid = str(data.get("vapid") or "")
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError) as e:
            # Perder o pareamento custa ler um QR de novo. Não vale travar.
            print(f"[Dashboard] could not read the paired phones: {e}")

    def _save(self) -> None:
        data = {
            "vapid": self._vapid,
            "devices": [
                {"id": k, **{f: d[f] for f in ("name", "created", "seen", "push", "passkey")}}
                for k, d in self._devices.items()
                if d["keep"]
            ],
        }
        tmp = self._path.with_name(self._path.name + ".tmp")
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
            os.replace(tmp, self._path)
        except OSError as e:
            print(f"[Dashboard] could not save the paired phones: {e}")

    # ── pareamento ───────────────────────────────────────────────────────────

    @staticmethod
    def _id(token: str) -> str:
        return hashlib.sha256(token.encode()).hexdigest()

    def add(self, name: str, keep: bool) -> tuple[str, str]:
        """(token para o aparelho guardar, id). `keep` = sobrevive a reinício."""
        token = secrets.token_urlsafe(32)
        now = time.time()
        with self._lock:
            while len(self._devices) >= _MAX_DEVICES:
                del self._devices[min(self._devices, key=lambda k: self._devices[k]["seen"])]
            device = self._id(token)
            self._devices[device] = {
                "name": name, "created": now, "seen": now, "keep": keep, "push": None,
                "passkey": None,
            }
            self._save()
        return token, device

    def check(self, token: str) -> str | None:
        """O id do aparelho dono do token, ou None."""
        device = self._id(token)
        with self._lock:
            entry = self._devices.get(device)
            if entry is None or time.time() - entry["seen"] > _MAX_IDLE:
                return None
            entry["seen"] = time.time()
            self._save()
            return device

    def remove_all(self, but: str | None = None) -> int:
        with self._lock:
            gone = [k for k in self._devices if k != but]
            for k in gone:
                del self._devices[k]
            self._save()
            return len(gone)

    def names(self) -> dict[str, str]:
        with self._lock:
            return {k: d["name"] for k, d in self._devices.items()}

    def passkey(self, device: str) -> dict | None:
        with self._lock:
            entry = self._devices.get(device)
            return dict(entry["passkey"]) if entry and entry["passkey"] else None

    def set_passkey(self, device: str, passkey: dict | None) -> bool:
        """Só para quem pareou por HTTPS: os outros somem ao fechar o JARVIS."""
        with self._lock:
            entry = self._devices.get(device)
            if entry is None or not entry["keep"]:
                return False
            entry["passkey"] = passkey
            self._save()
            return True

    def confirmers(self) -> list[str]:
        """Os aparelhos que podem confirmar uma ação."""
        with self._lock:
            return [k for k, d in self._devices.items() if d["passkey"]]

    # ── notificações ─────────────────────────────────────────────────────────

    def public_key(self) -> str:
        with self._lock:
            if not self._vapid:
                self._vapid = _new_private_key()
                self._save()
            return _public_key(self._vapid)

    def subscribe(self, device: str, subscription) -> bool:
        clean = None if subscription is None else clean_subscription(subscription)
        if subscription is not None and clean is None:
            return False
        with self._lock:
            entry = self._devices.get(device)
            if entry is None:
                return False
            entry["push"] = clean
            self._save()
            return True

    def push(self, title: str, body: str, contact: str, only: str | None = None) -> tuple[int, list[str]]:
        """(quantos serviços aceitaram, erros). Bloqueia na rede: chame fora do
        laço de eventos."""
        import requests

        with self._lock:
            targets = [
                (k, d["push"])
                for k, d in self._devices.items()
                if d["push"] and only in (None, k)
            ]
            vapid = self._vapid
        message = json.dumps({"title": title[:80], "body": body[:1000]}).encode()
        accepted, errors = 0, []
        for device, sub in targets:
            try:
                r = requests.post(
                    sub["endpoint"],
                    data=encrypt(message, _unb64(sub["keys"]["p256dh"]), _unb64(sub["keys"]["auth"])),
                    headers={
                        "Authorization": _vapid_header(vapid, sub["endpoint"], contact),
                        "Content-Encoding": "aes128gcm",
                        "Content-Type": "application/octet-stream",
                        "TTL": "86400",
                        "Urgency": "high",
                    },
                    timeout=10,
                    allow_redirects=False,
                )
            except Exception as e:
                errors.append(type(e).__name__)
                continue
            if r.status_code in (200, 201, 202, 204):
                accepted += 1
                continue
            errors.append(f"HTTP {r.status_code}")
            print(f"[Dashboard] push refused: HTTP {r.status_code} {r.text[:200]}")
            if r.status_code in (404, 410):  # o usuário desligou ou desinstalou
                with self._lock:
                    entry = self._devices.get(device)
                    if entry and entry["push"] == sub:
                        entry["push"] = None
                        self._save()
        return accepted, errors
