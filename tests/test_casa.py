"""Casa: um Home Assistant de mentira e aparelhos Tuya de mentira."""

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

HOUSE = {
    "light.sala": ["Luz da Sala", "off"], "light.quarto": ["Luz do Quarto", "on"],
    "light.fita": ["Fita LED", "off"], "switch.cafe": ["Cafeteira", "off"],
    "fan.sala": ["Ventilador da Sala", "off"], "cover.portao": ["Portão", "closed"],
    "lock.porta": ["Porta da Frente", "locked"], "climate.q": ["Ar do Quarto", "cool"],
    "scene.filme": ["Cena Filme", "x"], "switch.morta": ["Bomba", "off"],
}
AFTER = {"turn_on": "on", "turn_off": "off", "open_cover": "open", "close_cover": "closed",
         "unlock": "unlocked", "lock": "locked"}


@pytest.fixture
def house(monkeypatch):
    from plugins import smart_home as h

    state, calls = {k: list(v) for k, v in HOUSE.items()}, []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, body, code=200):
            raw = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            if self.headers["Authorization"] != "Bearer T":
                return self._send({}, 401)

            def show(k):
                return {"entity_id": k, "state": state[k][1],
                        "attributes": {"friendly_name": state[k][0]}}

            if self.path == "/api/states":
                return self._send([show(k) for k in state])
            self._send(show(self.path.split("/")[-1]))

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            service = self.path.split("/")[-1]
            entity = body["entity_id"]
            calls.append((service, body))
            if service in AFTER and entity not in ("switch.morta", "scene.filme"):
                state[entity][1] = AFTER[service]
            self._send([])

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    config = {"ha_url": f"http://127.0.0.1:{server.server_port}", "ha_token": "T"}
    monkeypatch.setattr(h, "get_plugin_config", lambda name: config)
    monkeypatch.setattr(h.time, "sleep", lambda s: None)

    class House:
        def __call__(self, action, device="", value=None):
            return h.run({"action": action, "device": device, "value": value})

        def on(self, entity):
            return state[entity][1]

    it = House()
    it.calls, it.config, it.module = calls, config, h
    yield it
    server.shutdown()
    server.server_close()


def test_liga_a_certa_e_so_ela(house):
    assert house("on", "luz da sala").startswith("status=done")
    assert house.on("light.sala") == "on" and house.on("fan.sala") == "off"


def test_ambiguo_ou_desconhecido_pergunta(house):
    out = house("off", "sala")
    assert out.startswith("status=ask") and "Ventilador" in out
    assert house("on", "piscina").startswith("status=ask")
    assert house.calls == []


def test_todas_as_luzes(house):
    house("off", "todas as luzes")
    assert all(house.on(k) == "off" for k in HOUSE if k.startswith("light"))


def test_brilho_cor_e_ar(house):
    house("brightness", "luz do quarto", "30%")
    assert house.calls[-1][1]["brightness_pct"] == 30
    house("color", "fita", "azul")
    assert "rgb_color" in house.calls[-1][1]
    house("temperature", "ar do quarto", "22")
    assert house.calls[-1][1]["temperature"] == 22


def test_aparelho_que_nao_obedeceu(house):
    """Só diz que ligou depois de ler o estado de volta."""
    assert house("on", "bomba").startswith("status=unverified")


def test_abrir_portao_e_porta_espera_o_botao(house, screen):
    assert "[CONFIRMATION_PENDING]" in house("on", "portão")
    assert house.calls == []
    screen.press(True)
    assert house.on("cover.portao") == "open"
    assert "[CONFIRMATION_PENDING]" in house("off", "porta da frente")
    screen.press(False)
    assert house.on("lock.porta") == "locked"
    assert house("on", "porta da frente").startswith("status=done")  # trancar é livre


def test_apagar_tudo_nao_mexe_em_porta(house):
    house("off", "tudo")
    assert house.on("lock.porta") == "locked" and house.on("cover.portao") == "closed"


def test_erro_de_configuracao_explicado(house):
    house.config["ha_token"] = "errado"
    assert "recusou o token" in house("list")
    house.config.clear()
    assert "nenhuma casa" in house("list")


def test_tuya(house, tmp_path, monkeypatch):
    tinytuya = pytest.importorskip("tinytuya")
    on = {}

    class Outlet:
        def __init__(self, dev_id, address, key, **k):
            self.id = dev_id

        def turn_on(self):
            on[self.id] = True

        def turn_off(self):
            on[self.id] = False

        def status(self):
            if self.id == "longe":
                return {"Error": "Timeout"}
            dps = "20" if isinstance(self, Bulb) else "1"
            return {"dps": {dps: on.get(self.id, False)}}

    class Bulb(Outlet):
        def set_brightness_percentage(self, v):
            on["brilho"] = v
            on[self.id] = True

    monkeypatch.setattr(tinytuya, "BulbDevice", Bulb)
    monkeypatch.setattr(tinytuya, "OutletDevice", Outlet)
    f = tmp_path / "devices.json"
    f.write_text(json.dumps([
        {"name": "Abajur", "id": "a", "key": "k", "ip": "10.0.0.5", "category": "dj"},
        {"name": "Tomada TV", "id": "b", "key": "k", "category": "cz"},
        {"name": "Longe", "id": "longe", "key": "k"}]), encoding="utf-8")
    house.config.clear()
    house.config["tuya_file"] = str(f)
    assert house("on", "abajur").startswith("status=done") and on["a"]
    assert house("toggle", "tomada da tv").startswith("status=done") and on["b"]
    house("brightness", "abajur", "40")
    assert on["brilho"] == 40
    assert house("toggle", "longe").startswith("status=failed")
