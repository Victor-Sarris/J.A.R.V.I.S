"""
smart_home.py — luzes, tomadas e o que mais a casa tiver.

"apaga a luz da sala", "põe o abajur em 30%", "deixa a fita azul".

DOIS CAMINHOS
    HOME ASSISTANT  Cobre quase qualquer marca, porque fala com todas. Precisa do
                    endereço e de um token de longa duração (no Home Assistant:
                    seu perfil → Segurança → Tokens de acesso de longa duração).

    TUYA            Lâmpadas e tomadas dos apps Smart Life e Tuya, direto pela rede
                    local, sem nuvem. Precisa do arquivo devices.json que o
                    comando `python -m tinytuya wizard` cria, com a chave de cada
                    aparelho.

    Os dois podem estar ligados juntos.

DIZER QUE FEZ SÓ DEPOIS DE VER
    O comando sai, e o estado é lido de volta do aparelho. "Apaguei" significa que
    ele respondeu que está apagado; sem essa resposta, sai `unverified`.

O QUE PEDE O BOTÃO
    Destrancar uma porta e abrir um portão, sempre: um pedido desses pode ter vindo
    de um texto que o assistente leu, e não de você.
"""

from __future__ import annotations

import json
import re
import sys
import time
import unicodedata
from pathlib import Path
from urllib.parse import urlsplit

from core import confirm
from core.lazyimport import installed
from core.outcome import ask, done, failed, unverified
from memory.config_manager import get_plugin_config

if getattr(sys, "frozen", False):
    _BASE = Path(sys.executable).parent
else:
    _BASE = Path(__file__).resolve().parent.parent

_NS = "smart_home"

PLUGIN = {
    "name": "smart_home",
    "description": (
        "Controla a casa do usuário: luzes, tomadas, ventiladores, cortinas, "
        "ar-condicionado e cenas. Use para 'apaga a luz da sala', 'liga o "
        "ventilador', 'luz do quarto em 30%', 'deixa a fita azul', 'está tudo "
        "apagado?'. NÃO é para o computador: o brilho da tela e o volume são "
        "computer_settings."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "enum": ["on", "off", "toggle", "brightness", "color",
                         "temperature", "status", "list"],
                "description": (
                    "on = ligar, abrir ou ativar cena; off = desligar ou fechar; "
                    "brightness e temperature usam 'value'; color usa 'value' com o "
                    "nome da cor; status = como está; list = o que existe na casa."
                ),
            },
            "device": {
                "type": "STRING",
                "description": (
                    "O aparelho como o usuário falou, no idioma dele: 'luz da sala', "
                    "'abajur', 'todas as luzes'."
                ),
            },
            "value": {
                "type": "STRING",
                "description": "Brilho 0-100, temperatura em graus, ou cor ('azul', '#ff8800').",
            },
        },
        "required": ["action"],
    },
    "tier": "extra",
    "brief": "Liga, desliga e ajusta luzes e aparelhos da casa.",
}

_COLORS = {
    "vermelho": (255, 0, 0), "red": (255, 0, 0), "verde": (0, 255, 0), "green": (0, 255, 0),
    "azul": (0, 60, 255), "blue": (0, 60, 255), "amarelo": (255, 200, 0),
    "yellow": (255, 200, 0), "laranja": (255, 100, 0), "orange": (255, 100, 0),
    "roxo": (150, 0, 255), "purple": (150, 0, 255), "rosa": (255, 60, 160),
    "pink": (255, 60, 160), "ciano": (0, 220, 255), "cyan": (0, 220, 255),
    "branco": (255, 255, 255), "white": (255, 255, 255),
}


class _Problem(Exception):
    """Algo que a pessoa pode resolver; o texto vai para ela."""


# ─────────────────────────────────────────────────────────────────────────────
#  Home Assistant
# ─────────────────────────────────────────────────────────────────────────────

_HA_KINDS = ("light", "switch", "fan", "cover", "climate", "scene", "script",
             "input_boolean", "media_player", "lock")


class _HomeAssistant:
    def __init__(self, url: str, token: str):
        parts = urlsplit(url if "://" in url else f"http://{url}")
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise _Problem("o endereço do Home Assistant não é válido")
        self._url = f"{parts.scheme}://{parts.netloc}"
        self._token = token

    def _call(self, method: str, path: str, body: dict | None = None):
        import requests

        try:
            r = requests.request(
                method, self._url + path, json=body, timeout=8, allow_redirects=False,
                headers={"Authorization": f"Bearer {self._token}"},
            )
        except requests.RequestException as e:
            raise _Problem(f"o Home Assistant não respondeu ({type(e).__name__})")
        if r.status_code in (401, 403):
            raise _Problem("o Home Assistant recusou o token")
        if r.status_code >= 300:
            raise _Problem(f"o Home Assistant respondeu HTTP {r.status_code}")
        try:
            return r.json()
        except ValueError:
            raise _Problem("quem respondeu nesse endereço não é o Home Assistant")

    def devices(self) -> list[dict]:
        out = []
        for s in self._call("GET", "/api/states"):
            entity = str(s.get("entity_id", ""))
            kind = entity.split(".", 1)[0]
            if kind not in _HA_KINDS:
                continue
            extra = s.get("attributes") or {}
            out.append({
                "hub": self, "id": entity, "kind": kind,
                "name": str(extra.get("friendly_name") or entity.split(".", 1)[-1]),
                "state": str(s.get("state", "unknown")),
            })
        return out

    def send(self, device: dict, action: str, value) -> None:
        kind, service, body = device["kind"], None, {"entity_id": device["id"]}
        if kind in ("scene", "script"):
            service = "turn_on" if action == "on" else None
        elif kind == "cover":
            service = {"on": "open_cover", "off": "close_cover", "toggle": "toggle"}.get(action)
        elif kind == "lock":
            service = {"on": "lock", "off": "unlock"}.get(action)
        elif action in ("on", "off", "toggle"):
            service = {"on": "turn_on", "off": "turn_off", "toggle": "toggle"}[action]
        elif action == "brightness" and kind == "light":
            service = "turn_on"
            body["brightness_pct"] = value
        elif action == "brightness" and kind == "fan":
            service = "set_percentage"
            body["percentage"] = value
        elif action == "color" and kind == "light":
            service = "turn_on"
            body["rgb_color"] = list(value)
        elif action == "temperature" and kind == "climate":
            service = "set_temperature"
            body["temperature"] = value
        if service is None:
            raise _Problem(f"'{device['name']}' não aceita esse comando")
        self._call("POST", f"/api/services/{kind}/{service}", body)

    def read(self, device: dict) -> str:
        return str(self._call("GET", f"/api/states/{device['id']}").get("state", "unknown"))


# ─────────────────────────────────────────────────────────────────────────────
#  Tuya, pela rede local
# ─────────────────────────────────────────────────────────────────────────────


class _Tuya:
    def __init__(self, path: Path):
        if not installed("tinytuya"):
            raise _Problem("falta o pacote tinytuya: pip install tinytuya")
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            raise _Problem(f"não consegui ler {path.name} ({type(e).__name__})")
        self._list = [d for d in data if isinstance(d, dict) and d.get("id") and d.get("key")]

    def devices(self) -> list[dict]:
        # Sem perguntar o estado: cada aparelho desligado da tomada custaria
        # segundos de espera. O estado é lido só de quem for usado.
        return [{
            "hub": self, "id": d["id"], "state": "unknown", "raw": d,
            "name": str(d.get("name") or d["id"]),
            "kind": "light" if self._is_bulb(d) else "switch",
        } for d in self._list]

    @staticmethod
    def _is_bulb(d: dict) -> bool:
        codes = json.dumps(d.get("mapping") or {})
        return d.get("category") in ("dj", "dd", "fwd", "xdd", "dc") or "bright_value" in codes

    @staticmethod
    def _connect(device: dict):
        import tinytuya

        raw = device["raw"]
        address = raw.get("ip") or None
        kind = tinytuya.BulbDevice if device["kind"] == "light" else tinytuya.OutletDevice
        try:
            version = float(raw.get("version") or 3.3)
        except (TypeError, ValueError):
            version = 3.3
        d = kind(raw["id"], address, raw["key"], version=version,
                 connection_timeout=4, connection_retry_limit=2, connection_retry_delay=1)
        return d

    @staticmethod
    def _answer(device: dict, reply) -> dict:
        if isinstance(reply, dict) and reply.get("Error"):
            raise _Problem(f"'{device['name']}' não respondeu: {str(reply['Error'])[:80]}")
        return reply if isinstance(reply, dict) else {}

    def send(self, device: dict, action: str, value) -> None:
        link, light = self._connect(device), device["kind"] == "light"
        if action == "toggle":
            action = "off" if self._on(self._answer(device, link.status())) else "on"
        if action == "on":
            reply = link.turn_on()
        elif action == "off":
            reply = link.turn_off()
        elif action == "brightness" and light:
            reply = link.set_brightness_percentage(value) if value else link.turn_off()
        elif action == "color" and light:
            reply = link.set_colour(*value)
        else:
            raise _Problem(f"'{device['name']}' não aceita esse comando")
        self._answer(device, reply)

    @staticmethod
    def _on(reply: dict) -> bool | None:
        dps = reply.get("dps") or {}
        for key in ("20", "1"):  # lâmpadas novas usam 20; tomadas e antigas, 1
            if isinstance(dps.get(key), bool):
                return dps[key]
        return None

    def read(self, device: dict) -> str:
        state = self._on(self._answer(device, self._connect(device).status()))
        return "unknown" if state is None else "on" if state else "off"


# ─────────────────────────────────────────────────────────────────────────────
#  Escolher o aparelho
# ─────────────────────────────────────────────────────────────────────────────

_SAME = {"luzes": "luz", "lampada": "luz", "lampadas": "luz", "light": "luz",
         "lights": "luz", "lamp": "luz", "tomadas": "tomada", "plug": "tomada",
         "switch": "tomada", "ventiladores": "ventilador", "fan": "ventilador",
         "ar": "ar", "condicionado": "ar", "air": "ar", "cortinas": "cortina",
         "persiana": "cortina", "curtain": "cortina"}
_DROP = set("a o as os da do das dos de no na nos nas the of in all todas todos toda "
            "todo tudo everything casa minha meu my".split())
_KIND_WORDS = {"luz": "light", "tomada": "switch", "ventilador": "fan",
               "cortina": "cover", "ar": "climate"}


def _words(text: str) -> list[str]:
    text = unicodedata.normalize("NFKD", str(text))
    text = "".join(c for c in text if not unicodedata.combining(c)).lower()
    return re.findall(r"[a-z0-9]+", text)


def _choose(devices: list[dict], wanted: str) -> tuple[list[dict], bool]:
    """(os que combinam, se a pessoa pediu todos)."""
    raw = _words(wanted)
    everything = bool({"todas", "todos", "tudo", "all", "everything"} & set(raw))
    plural = everything or any(w in ("luzes", "lampadas", "lights", "tomadas",
                                     "ventiladores", "cortinas") for w in raw)
    need = {_SAME.get(w, w) for w in raw if w not in _DROP}
    if everything and not need:
        return [d for d in devices if d["kind"] in ("light", "switch", "fan")], True

    exact = [d for d in devices if _words(d["name"]) == raw]
    if exact:
        return exact[:1], False
    kinds = {_KIND_WORDS[w] for w in need if w in _KIND_WORDS}
    found = []
    for d in devices:
        have = {_SAME.get(w, w) for w in _words(d["name"])}
        # "luz da sala" acha "Sala" se ela for uma lâmpada
        rest = {w for w in need if w not in have and _KIND_WORDS.get(w) != d["kind"]}
        if need and not rest and (not kinds or d["kind"] in kinds or need <= have):
            found.append(d)
    return found, plural


def _hubs() -> tuple[list, list[str]]:
    config = get_plugin_config(_NS)
    hubs, problems = [], []
    url, token = str(config.get("ha_url") or "").strip(), str(config.get("ha_token") or "").strip()
    if url and token:
        try:
            hubs.append(_HomeAssistant(url, token))
        except _Problem as e:
            problems.append(str(e))
    given = str(config.get("tuya_file") or "").strip().strip('"')
    tuya = Path(given) if given else _BASE / "config" / "tuya_devices.json"
    if given or tuya.exists():
        try:
            hubs.append(_Tuya(tuya))
        except _Problem as e:
            problems.append(str(e))
    return hubs, problems


def _all_devices() -> tuple[list[dict], list[str]]:
    hubs, problems = _hubs()
    devices = []
    for hub in hubs:
        try:
            devices += hub.devices()
        except _Problem as e:
            problems.append(str(e))
    return devices, problems


# ─────────────────────────────────────────────────────────────────────────────
#  Ações
# ─────────────────────────────────────────────────────────────────────────────


def _value(action: str, value):
    text = str(value if value is not None else "").strip().lower()
    if action == "color":
        if re.fullmatch(r"#?[0-9a-f]{6}", text):
            text = text.lstrip("#")
            return tuple(int(text[i:i + 2], 16) for i in (0, 2, 4))
        rgb = next((_COLORS[w] for w in _words(text) if w in _COLORS), None)
        if rgb is None:
            raise _Problem(f"não conheço a cor '{text}'")
        return rgb
    if action in ("brightness", "temperature"):
        number = re.search(r"-?\d+(?:[.,]\d+)?", text)
        if not number:
            raise _Problem("falta dizer o valor")
        n = float(number.group().replace(",", "."))
        if action == "brightness":
            return max(0, min(100, round(n)))
        if not 10 <= n <= 35:
            raise _Problem("a temperatura precisa ficar entre 10 e 35 graus")
        return n
    return None


_AFTER = {"on": {"on", "open", "opening", "locked", "playing", "idle", "heat", "cool",
                 "auto", "heat_cool", "dry", "fan_only"},
          "off": {"off", "closed", "closing", "unlocked", "standby"}}


def _apply(devices: list[dict], action: str, value) -> str:
    ok, unsure, bad = [], [], []
    for d in devices:
        try:
            before = d["hub"].read(d) if action == "toggle" else ""
            d["hub"].send(d, action, value)
            if d["kind"] in ("scene", "script"):
                ok.append(d["name"])
                continue
            state = "unknown"
            for wait in (0.3, 0.7, 1.5):
                time.sleep(wait)
                state = d["hub"].read(d)
                good = (state != before if action == "toggle"
                        else state in _AFTER["off" if action == "off" or value == 0 else "on"])
                if good:
                    break
            (ok if good else unsure).append(f"{d['name']} ({state})")
        except _Problem as e:
            bad.append(str(e))
        except Exception as e:
            bad.append(f"{d['name']}: {type(e).__name__}")
    facts = {"action": action, "devices": ", ".join(ok) or None}
    if bad:
        return (unverified if ok or unsure else failed)("smart_home", "; ".join(bad), **facts)
    if unsure:
        return unverified("smart_home", "o comando foi, mas o estado não mudou em: "
                          + ", ".join(unsure), **facts)
    return done("smart_home", **facts)


def run(parameters: dict, player=None, session_memory=None) -> str:
    action = str(parameters.get("action") or "").strip().lower()
    devices, problems = _all_devices()
    if not devices:
        return failed("smart_home", "; ".join(problems) or (
            "nenhuma casa configurada. Em Configurações do plugin → CASA, informe o "
            "Home Assistant ou o arquivo da Tuya"))

    if action == "list":
        return done("smart_home", devices="; ".join(
            f"{d['name']} [{d['kind']}]" for d in devices[:80]),
            total=len(devices), problems="; ".join(problems) or None)

    wanted = str(parameters.get("device") or "").strip()
    found, plural = _choose(devices, wanted)
    if not wanted or not found:
        return ask("smart_home", "qual aparelho?" if not wanted
                   else f"não achei '{wanted}' na casa. Qual destes?",
                   options=", ".join(d["name"] for d in devices[:30]))
    if len(found) > 1 and not plural and action != "status":
        return ask("smart_home", "mais de um combina. Qual deles?",
                   options=", ".join(d["name"] for d in found[:12]))

    if action == "status":
        rows = []
        for d in found[:20]:
            try:
                rows.append(f"{d['name']}: {d['hub'].read(d)}")
            except _Problem as e:
                rows.append(str(e))
        return done("smart_home", states="; ".join(rows))
    if action not in ("on", "off", "toggle", "brightness", "color", "temperature"):
        return failed("smart_home", "ação desconhecida")
    try:
        value = _value(action, parameters.get("value"))
    except _Problem as e:
        return ask("smart_home", str(e))

    risky = [d for d in found if (d["kind"] == "lock" and action != "on")
             or (d["kind"] == "cover" and action != "off")]
    if risky:
        names = ", ".join(d["name"] for d in risky)

        def _go() -> str:
            result = _apply(found, action, value)
            if player and hasattr(player, "request_say"):
                player.request_say(result)
            return result

        return confirm.request(
            key="smart_home", title=f"Abrir ou destrancar: {names[:80]}",
            detail="Pedido feito ao JARVIS agora.", run=_go)
    return _apply(found, action, value)


def _test(values: dict) -> tuple[bool, str]:
    devices, problems = _all_devices()
    if not devices:
        return False, "; ".join(problems) or "Preencha o Home Assistant ou o arquivo da Tuya."
    text = f"{len(devices)} aparelhos: " + ", ".join(d["name"] for d in devices[:6])
    return True, text + ("…" if len(devices) > 6 else "") + (
        f"  ({'; '.join(problems)})" if problems else "")


PLUGIN_SETTINGS = {
    "namespace": _NS,
    "title": "CASA",
    "fields": [
        {"key": "ha_url", "label": "Home Assistant: endereço", "type": "text",
         "placeholder": "http://homeassistant.local:8123"},
        {"key": "ha_token", "label": "Home Assistant: token", "type": "password"},
        {"key": "tuya_file", "label": "Tuya: arquivo devices.json", "type": "text",
         "placeholder": r"C:\Users\voce\devices.json"},
    ],
    "action": {"label": "TESTAR", "run": _test},
}
