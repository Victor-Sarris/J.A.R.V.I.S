"""O celular: parear, conversar, avisar, ouvir e confirmar com a digital."""

import asyncio
import hashlib
import json
import os

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

from core import confirm
from dashboard import passkey, phones, tailscale

b64, unb64 = phones._b64, phones._unb64
SITE = "https://pc.rede.ts.net"


# ── notificações ──────────────────────────────────────────────────────────────


def test_criptografia_igual_ao_exemplo_oficial():
    """RFC 8291, apêndice A: a mesma entrada tem de dar exatamente a mesma saída."""
    private = ec.derive_private_key(
        int.from_bytes(unb64("yfWPiYE-n46HLnH0KqZOF1fJJU3MYrct3AELtAQ-oRw"), "big"),
        ec.SECP256R1())
    out = phones.encrypt(
        b"When I grow up, I want to be a watermelon",
        unb64("BCVxsr7N_eNgVRqvHtD0zTZsEc6-VV-JvLexhqUzORcxaOzi6-AYWXvTBHm4bjyPjs7Vd8pZ"
              "GH6SRpkNtoIAiw4"),
        unb64("BTBZMqHH6r4Tts7J_aSIgg"), salt=unb64("DGv6ra1nlYgDCS1FRnbzlw"),
        private=private)
    assert b64(out) == (
        "DGv6ra1nlYgDCS1FRnbzlwAAEABBBP4z9KsN6nGRTbVYI_c7VJSPQTBtkgcy27mlmlMoZIIgDll6e3v"
        "CYLocInmYWAmS6TlzAC8wEqKK6PBru3jl7A_yl95bQpu6cVPTpK4Mqgkf1CXztLVBSt2Ks3oZwbuwXP"
        "XLWyouBWLVWGNWQexSgSxsj_Qulcy4a-fN")


@pytest.fixture
def book(tmp_path):
    b = phones.PhoneBook(tmp_path / "celulares.json")
    b.token, b.device = b.add("Android", True)
    key = ec.generate_private_key(ec.SECP256R1()).public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    b.sub = {"endpoint": "https://fcm.googleapis.com/x",
             "keys": {"p256dh": b64(key), "auth": b64(os.urandom(16))}}
    return b


def test_aviso_vai_assinado_e_cifrado(book, monkeypatch):
    sent = []

    class Reply:
        status_code, text = 201, ""

    monkeypatch.setattr("requests.post", lambda url, **k: sent.append(k) or Reply)
    book.public_key()  # o celular só consegue se inscrever depois de recebê-la
    assert book.subscribe(book.device, book.sub)
    assert book.push("Título", "segredo", SITE)[0] == 1
    assert b"segredo" not in sent[0]["data"]
    token, public = sent[0]["headers"]["Authorization"].removeprefix("vapid t=").split(", k=")
    head, claims, signature = token.split(".")
    raw = unb64(signature)
    ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), unb64(public)).verify(
        encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big")),
        f"{head}.{claims}".encode(), ec.ECDSA(hashes.SHA256()))
    assert json.loads(unb64(claims))["aud"] == "https://fcm.googleapis.com"
    Reply.status_code = 410  # o celular desinstalou: não insistir
    book.push("T", "x", SITE)
    sent.clear()
    assert book.push("T", "x", SITE)[0] == 0 and sent == []


@pytest.mark.parametrize("endpoint", [
    "http://a.com/x", "https://192.168.0.1/x", "https://localhost/x", "https://127.0.0.1/x"])
def test_inscricao_que_apontaria_para_dentro_da_rede(book, endpoint):
    assert not book.subscribe(book.device, {**book.sub, "endpoint": endpoint})


def test_pareamento_sobrevive_a_reinicio(book, tmp_path):
    again = phones.PhoneBook(tmp_path / "celulares.json")
    assert again.check(book.token) == book.device and again.check("outro") is None
    assert book.token not in (tmp_path / "celulares.json").read_text("utf-8")
    (tmp_path / "celulares.json").write_text("{lixo", encoding="utf-8")
    assert phones.PhoneBook(tmp_path / "celulares.json").names() == {}


# ── Tailscale ─────────────────────────────────────────────────────────────────

HOST, TARGET = "pc.rede.ts.net", "http://127.0.0.1:8000"


def _web(port, to):
    return {"TCP": {str(port): {"HTTPS": True}},
            "Web": {f"{HOST}:{port}": {"Handlers": {"/": {"Proxy": to}}}}}


@pytest.mark.parametrize("serving, url, publishes", [
    ({}, f"https://{HOST}", True),
    (_web(443, TARGET), f"https://{HOST}", False),                            # já estava
    (_web(443, "http://127.0.0.1:3000"), f"https://{HOST}:8443", True),       # é de outro
    ({**_web(443, TARGET), "AllowFunnel": {f"{HOST}:443": True}},             # é público
     f"https://{HOST}:8443", True),
])
def test_endereco_seguro(monkeypatch, serving, url, publishes):
    ran = []

    def run(cli, *args, timeout=10):
        ran.append(args)
        if args[0] == "status":
            return 0, json.dumps({"BackendState": "Running", "Self": {"DNSName": HOST + "."}})
        return 0, json.dumps(serving) if args[1] == "status" else ""

    monkeypatch.setattr(tailscale, "_find_cli", lambda: "tailscale")
    monkeypatch.setattr(tailscale, "_run", run)
    assert tailscale.ensure(8000)[0] == url
    assert any("--bg" in a for a in ran) == publishes
    assert not any("funnel" in " ".join(a) for a in ran)


# ── servidor ──────────────────────────────────────────────────────────────────


class Finger:
    """Um celular com leitor de digital."""

    def __init__(self, origin=SITE):
        self.key, self.origin, self.id = ec.generate_private_key(ec.SECP256R1()), origin, "abc"

    def _data(self, kind, challenge, flags):
        host = self.origin.removeprefix("https://")
        return (json.dumps({"type": kind, "challenge": challenge,
                            "origin": self.origin}).encode(),
                hashlib.sha256(host.encode()).digest() + bytes([flags]) + bytes(4))

    def enrol(self, challenge):
        client, auth = self._data("webauthn.create", challenge, 0x05)
        public = self.key.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
        return {"id": self.id, "clientDataJSON": b64(client), "authenticatorData": b64(auth),
                "publicKey": b64(public)}

    def sign(self, challenge, flags=0x05):
        client, auth = self._data("webauthn.get", challenge, flags)
        signature = self.key.sign(auth + hashlib.sha256(client).digest(),
                                  ec.ECDSA(hashes.SHA256()))
        return {"id": self.id, "clientDataJSON": b64(client), "authenticatorData": b64(auth),
                "signature": b64(signature)}


@pytest.fixture
def phone(screen, monkeypatch):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from dashboard import server

    monkeypatch.setattr(server, "_ensure_network_access", lambda *p: None)
    d = server.DashboardServer()
    d._secure_url = SITE
    with TestClient(d.app, base_url="https://testserver") as web:
        d._loop = web.portal.call(_loop)
        web.server = d
        paired = web.post("/login", json={"pin": d.new_key()}).json()
        web.token = paired["token"]
        web.headers["Authorization"] = f"Bearer {web.token}"
        yield web


async def _loop():
    return asyncio.get_running_loop()


def test_codigo_vale_uma_vez_e_chute_cansa(phone):
    code = phone.server.new_key()
    assert phone.post("/login", json={"pin": code}).status_code == 200
    assert phone.post("/login", json={"pin": code}).status_code == 401
    assert 429 in [phone.post("/login", json={"pin": "ERRADO"}).status_code for _ in range(12)]


@pytest.mark.parametrize("path", ["/api/command", "/api/push", "/api/confirm",
                                  "/api/confirm/begin", "/api/passkey/begin",
                                  "/api/passkey/finish", "/api/revoke-devices"])
def test_sem_parear_nao_entra(phone, path):
    phone.headers["Authorization"] = "Bearer inventado"
    assert phone.post(path, json={}).status_code == 401


def test_aberto_para_a_internet_nao_atende(phone):
    assert phone.get("/", headers={"Tailscale-Funnel-Request": "?1"}).status_code == 403


def test_conversa(phone):
    d = phone.server
    with phone.websocket_connect(f"/ws?token={phone.token}") as ws:
        assert ws.receive_json()["type"] == "hello"
        ws.send_json({"type": "ping"})
        while ws.receive_json()["type"] != "pong":
            pass
        ws.send_json({"type": "command", "text": "abre o spotify"})
        ws.send_json({"type": "ping"})
        while ws.receive_json()["type"] != "pong":
            pass
    assert d._command_queue.get_nowait() == "abre o spotify"


def test_arquivo_do_pc_aparece_e_baixa(phone, tmp_path):
    d = phone.server
    d._uploads_dir = tmp_path / "enviados"
    d._uploads_dir.mkdir()
    (tmp_path / "Relatório final.pdf").write_bytes(b"conteudo")
    with phone.websocket_connect(f"/ws?token={phone.token}") as ws:
        assert ws.receive_json()["type"] == "hello"
        assert d.share_file(tmp_path / "Relatório final.pdf")["errors"] == []
        while (message := ws.receive_json())["type"] != "file_received":
            pass
    assert message["name"] == "Relatório final.pdf"
    got = phone.get(f"/uploads/{message['name']}?token={phone.token}")
    assert got.content == b"conteudo"
    assert phone.get(f"/uploads/{message['name']}?token=x").status_code == 401


def test_ouvir_no_celular(phone):
    d = phone.server

    async def play():
        d.feed_speaker(b"\1\2" * 100)

    with phone.websocket_connect(f"/ws/speaker?token={phone.token}&solo=1") as ws:
        for _ in range(100):
            if d.speaker_count:
                break
            phone.portal.call(asyncio.sleep, 0.01)
        assert d.speaker_solo
        phone.portal.call(play)
        assert ws.receive_bytes() == b"\1\2" * 100
        d.flush_speaker()
        assert ws.receive_text() == "flush"


def _enrol(phone, screen, finger):
    challenge = phone.post("/api/passkey/begin").json()["challenge"]
    assert phone.post("/api/passkey/finish", json=finger.enrol(challenge)).json()["ok"]


def _begin(phone):
    wanted = confirm.current()["id"]
    return wanted, phone.post("/api/confirm/begin", json={"id": wanted}).json().get("challenge")


def test_confirmar_com_a_digital(phone, screen):
    ran, finger = [], Finger()
    _enrol(phone, screen, finger)
    assert phone.server._phones.confirmers() == []  # o PC ainda não deixou
    screen.press(True)
    assert len(phone.server._phones.confirmers()) == 1

    confirm.request("k", "Desligar o PC", "", lambda: ran.append(1) or "ok")
    wanted, challenge = _begin(phone)
    proof = finger.sign(challenge)
    assert phone.post("/api/confirm",
                      json={"id": wanted, "accept": True, "proof": proof}).status_code == 200
    phone.portal.call(asyncio.sleep, 0.2)
    assert ran == [1]
    # a mesma assinatura não serve para o próximo pedido
    confirm.request("k", "Apagar tudo", "", lambda: ran.append(2) or "ok")
    wanted, _ = _begin(phone)
    assert phone.post("/api/confirm",
                      json={"id": wanted, "accept": True, "proof": proof}).status_code == 403
    assert ran == [1]


@pytest.mark.parametrize("cheat", ["outra chave", "outro site", "sem digital", "sem prova"])
def test_prova_errada_nao_confirma(phone, screen, cheat):
    ran, finger = [], Finger()
    _enrol(phone, screen, finger)
    screen.press(True)
    confirm.request("k", "Desligar o PC", "", lambda: ran.append(1) or "ok")
    wanted, challenge = _begin(phone)
    proof = {
        "outra chave": lambda: Finger().sign(challenge),
        "sem digital": lambda: finger.sign(challenge, flags=0x01),
        "sem prova": dict,
    }.get(cheat)
    if proof is None:
        finger.origin = "https://golpe.com"
        proof = lambda: finger.sign(challenge)  # noqa: E731
    answer = phone.post("/api/confirm", json={"id": wanted, "accept": True, "proof": proof()})
    assert answer.status_code == 403 and ran == []
    assert confirm.current()["id"] == wanted  # o pedido continua de pé


def test_celular_sem_digital_so_pode_cancelar(phone, screen):
    ran = []
    confirm.request("k", "Desligar o PC", "", lambda: ran.append(1) or "ok")
    wanted, challenge = _begin(phone)
    assert challenge is None
    assert phone.post("/api/confirm", json={"id": wanted, "accept": True}).status_code == 403
    assert phone.post("/api/confirm", json={"id": wanted, "accept": False}).status_code == 200
    assert ran == [] and confirm.current() is None


def test_desafio_vence_e_so_vale_uma_vez(monkeypatch):
    c = passkey.Challenges()
    code = c.new("a", "x")
    assert c.take("b", "x") == "" and c.take("a", "x") == code and c.take("a", "x") == ""
    c.new("a", "x")
    now = passkey.time.monotonic()
    monkeypatch.setattr(passkey.time, "monotonic", lambda: now + 121)
    assert c.take("a", "x") == ""
