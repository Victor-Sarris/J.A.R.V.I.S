"""
pc_location.py — onde ESTE computador está.

Diferente de localização de celular: um desktop não se move, então "tempo
real" só significa algo em laptop. As três fontes, em ordem de prioridade:

  MANUAL    config/pc_location.json, que você edita à mão. Melhor para
            desktop parado — preciso, confiável, offline, sem permissão.
            Você diz "estou na Rua X, número Y", ele guarda.

  WINDOWS   Windows.Devices.Geolocation via winrt. Precisa de "Serviços
            de Localização" ativos em Configurações → Privacidade →
            Localização. Usa triangulação de Wi-Fi — precisão típica de
            20-100 m em área urbana, pior no campo. É o mesmo mecanismo
            que o Maps do Windows usa, então se o Maps te localiza, isto
            também localiza.

            Exige o pacote winrt (não vem no requirements): a mensagem de
            erro diz qual. Sem ele, cai para o IP.

  IP        ipapi.co, e ipwho.is se o primeiro falhar. ~25 km. Funciona em
            qualquer SO, sem permissão, mas mente se você usa VPN (diz o
            país do servidor) e erra na cidade quando o provedor usa NAT
            grande.

LUGAR PELO NOME
    "Estou em Sobral" ou "quanto dá daqui até Recife?" não precisam de
    coordenadas: o nome vira coordenada no geocoding do Open-Meteo (nível de
    cidade, sem chave). Antes o modelo tinha de inventar latitude e longitude.

MACOS E LINUX NÃO TÊM NATIVO AQUI
    CoreLocation no macOS exige um app bundle assinado com
    NSLocationUsageDescription — impossível de um script Python sem
    empacotar como .app, o que sai completamente do escopo de um plugin.
    GeoClue2 no Linux exige o daemon rodando e configurado para permitir
    apps fora de sandbox; em muitas distros o padrão é negar.
    Em ambos: manual ou IP, e o plugin reporta qual foi usado.

O RESULTADO SEMPRE DIZ A FONTE E A PRECISÃO
    O modelo lê source="ip" accuracy_km=25 e diz "aproximadamente em São
    Paulo". Lê source="manual" e diz "na Rua Augusta, 1500". O mesmo
    fato, frases diferentes — e o usuário não é enganado por uma
    precisão que o dado não tem.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from core.outcome import ask, done, failed, started

if getattr(sys, "frozen", False):
    _BASE = Path(sys.executable).parent
else:
    _BASE = Path(__file__).resolve().parent.parent

_CONFIG = _BASE / "config" / "pc_location.json"

_FRESH = {"windows": 30, "ip": 300}  # segundos; a manual é um arquivo, lido na hora
_POLL = {"manual": 3_600, "windows": 15, "ip": 300}

_WATCH_DEFAULT_MIN = 30
_WATCH_MAX_MIN = 240
_WATCH_DEFAULT_THRESHOLD_M = 200
_WATCH_COOLDOWN_MIN = 3


PLUGIN = {
    "name": "pc_location",
    "description": (
        "Retorna a localização DESTE computador: cidade, coordenadas, "
        "precisão e fonte (manual, windows ou ip). Use quando o usuário "
        "perguntar 'onde eu estou?', 'em que cidade estou?', 'que horas "
        "são aqui?', 'que tempo faz aqui?', 'que distância até X?' (com "
        "near_name, ou near_lat/near_lon; é em linha reta). action='watch' "
        "acompanha mudanças (útil em laptop, inútil em desktop). "
        "action='set_manual' fixa a localização no config ('estou em "
        "Fortaleza': só manual_name basta). NÃO use para localização de celular "
        "nem para rastrear outra pessoa."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "description": "'current', 'watch', 'stop', 'set_manual' ou 'clear_manual'.",
            },
            "near_lat": {
                "type": "NUMBER",
                "description": "Latitude de referência (opcional).",
            },
            "near_lon": {
                "type": "NUMBER",
                "description": "Longitude de referência (opcional).",
            },
            "near_name": {
                "type": "STRING",
                "description": "Nome do ponto de referência (opcional).",
            },
            "manual_lat": {
                "type": "NUMBER",
                "description": "Latitude (para set_manual), só se o usuário informar.",
            },
            "manual_lon": {
                "type": "NUMBER",
                "description": "Longitude (para set_manual), só se o usuário informar.",
            },
            "manual_name": {
                "type": "STRING",
                "description": (
                    "Local (para set_manual). Sem coordenadas, a cidade, com o "
                    "estado ou país se souber: 'Sobral, Ceará'."
                ),
            },
            "duration_minutes": {
                "type": "INTEGER",
                "description": f"Duração do watch em min (padrão {_WATCH_DEFAULT_MIN}, máx {_WATCH_MAX_MIN}).",
            },
            "move_threshold_meters": {
                "type": "INTEGER",
                "description": f"Distância mínima para avisar (padrão {_WATCH_DEFAULT_THRESHOLD_M}).",
            },
        },
        "required": [],
    },
    "behavior": "BLOCKING",
    "tier": "extra",
    "brief": "Localização do PC.",
}


# ─── Cache em memória ────────────────────────────────────────────────────────

_cache_lock = threading.Lock()
_last_known: Optional[dict] = None


def _store(loc: dict) -> None:
    global _last_known
    with _cache_lock:
        _last_known = dict(loc)


def _cached() -> Optional[dict]:
    with _cache_lock:
        if _last_known is None:
            return None
        if time.time() - _last_known["at"] > _FRESH.get(_last_known["source"], 0):
            return None
        return dict(_last_known)


# ─── Config manual ───────────────────────────────────────────────────────────


def _load_config() -> dict:
    try:
        return json.loads(_CONFIG.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _save_config(data: dict) -> None:
    _CONFIG.parent.mkdir(parents=True, exist_ok=True)
    tmp = _CONFIG.with_name(_CONFIG.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, _CONFIG)


# ─── Fontes ──────────────────────────────────────────────────────────────────


def _number(value) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _coordinates(lat, lon) -> tuple[float, float] | None:
    lat, lon = _number(lat), _number(lon)
    if lat is None or lon is None or abs(lat) > 90 or abs(lon) > 180:
        return None
    return lat, lon


def _geocode(name: str) -> tuple[list[dict], str]:
    """(lugares com esse nome, o mais provável primeiro; motivo da falha)."""
    import requests

    # A busca quer "cidade, estado ou país"; mais que isso não acha nada.
    parts = [p.strip() for p in name.split(",") if p.strip()]
    query = ", ".join((parts[0], parts[-1])) if len(parts) > 1 else name
    for wanted in dict.fromkeys((query, parts[0] if parts else name)):
        try:
            r = requests.get(
                "https://geocoding-api.open-meteo.com/v1/search",
                params={"name": wanted, "count": 5, "language": "pt"}, timeout=8)
            r.raise_for_status()
            found = r.json().get("results") or []
        except Exception as e:
            return [], f"não consegui procurar o lugar ({type(e).__name__})"
        places = [
            {"lat": spot[0], "lon": spot[1], "city": str(p.get("name") or "")[:80],
             "region": str(p.get("admin1") or "")[:80],
             "country": str(p.get("country") or "")[:80],
             "timezone": str(p.get("timezone") or "")[:64],
             "people": _number(p.get("population")) or 0}
            for p in found if (spot := _coordinates(p.get("latitude"), p.get("longitude")))
        ]
        if places:
            return places, ""
    return [], f"não achei nenhum lugar chamado '{name[:60]}'"


def _place(p: dict) -> str:
    return ", ".join(x for x in (p["city"], p["region"], p["country"]) if x)


def _choose(places: list[dict], asked: str) -> dict | None:
    """O lugar certo, ou None se houver dois igualmente prováveis."""
    first = places[0]
    if "," in asked:
        return first
    same = [p for p in places[1:] if p["city"].lower() == first["city"].lower()
            and p["region"] != first["region"]]
    if any(p["people"] * 4 > first["people"] for p in same):
        return None
    return first


def _source_manual() -> tuple[bool, "dict | str"]:
    cfg = _load_config()
    if not cfg.get("manual"):
        return False, "manual não configurado"
    try:
        lat = float(cfg["lat"])
        lon = float(cfg["lon"])
    except (KeyError, TypeError, ValueError):
        return False, "config manual sem lat/lon válidos"
    return True, {
        "lat": lat,
        "lon": lon,
        "city": str(cfg.get("city") or "")[:80],
        "region": str(cfg.get("region") or "")[:80],
        "country": str(cfg.get("country") or "")[:80],
        "timezone": str(cfg.get("timezone") or "")[:64],
        "name": str(cfg.get("name") or "")[:80],
        "accuracy_km": _number(cfg.get("accuracy_km")) or 0.0,
        "source": "manual",
        "at": time.time(),
    }


def _source_windows() -> tuple[bool, "dict | str"]:
    try:
        from winrt.windows.devices.geolocation import Geolocator
    except ImportError:
        return False, (
            "winrt não instalado — pip install winrt-runtime "
            "winrt-Windows.Devices.Geolocation winrt-Windows.Foundation"
        )
    except Exception as e:
        return False, f"winrt indisponível: {type(e).__name__}: {e}"

    async def _get():
        locator = Geolocator()
        # request_access_async devolve ALLOWED / DENIED / UNSPECIFIED
        try:
            access = await locator.request_access_async()
        except Exception as e:
            raise RuntimeError(f"request_access falhou: {e}")
        # ALLOWED vale 1. É um IntEnum: str() dele dá "1", e comparar o texto com
        # "ALLOWED" recusava até quem tinha dado a permissão.
        if int(access) != 1:
            raise PermissionError(
                "Serviços de Localização bloqueados. Habilite em "
                "Configurações → Privacidade e segurança → Localização."
            )
        pos = await locator.get_geoposition_async()
        c = pos.coordinate
        p = c.point.position
        return {
            "lat": p.latitude,
            "lon": p.longitude,
            "accuracy_m": c.accuracy,
        }

    try:
        # asyncio.run() falha se já houver loop rodando na thread corrente.
        # Plugins rodam em executor threads (sem loop), então é seguro.
        result = asyncio.run(_get())
    except PermissionError as e:
        return False, str(e)
    except Exception as e:
        return False, f"WinRT: {type(e).__name__}: {e}"

    return True, {
        "lat": result["lat"],
        "lon": result["lon"],
        "city": "",
        "region": "",
        "country": "",
        "timezone": "",
        "name": "",
        "accuracy_km": float(result["accuracy_m"]) / 1000.0,
        "source": "windows",
        "at": time.time(),
    }


def _ipapi() -> dict:
    d = _get_json("https://ipapi.co/json/")
    return {**d, "country": d.get("country_name") or d.get("country")}


def _ipwhois() -> dict:
    d = _get_json("https://ipwho.is/")
    if d.get("success") is False:
        raise ValueError("recusado")
    return {**d, "timezone": (d.get("timezone") or {}).get("id")}


def _get_json(url: str) -> dict:
    import requests

    r = requests.get(url, timeout=6, headers={"User-Agent": "JARVIS-pc_location/1.0"})
    r.raise_for_status()
    return r.json()


def _source_ip() -> tuple[bool, "dict | str"]:
    errors = []
    for service in (_ipapi, _ipwhois):  # o primeiro tem limite diário
        try:
            d = service()
            spot = _coordinates(d.get("latitude"), d.get("longitude"))
            if spot is None:
                raise ValueError("sem coordenadas")
        except Exception as e:
            errors.append(f"{service.__name__.strip('_')}: {type(e).__name__}")
            continue
        return True, {
            "lat": spot[0],
            "lon": spot[1],
            "city": str(d.get("city") or "")[:80],
            "region": str(d.get("region") or "")[:80],
            "country": str(d.get("country") or "")[:80],
            "timezone": str(d.get("timezone") or "")[:64],
            "name": "",
            "accuracy_km": 25.0,
            "source": "ip",
            "at": time.time(),
        }
    return False, "consulta de IP falhou: " + ", ".join(errors)


def _name_the_city(loc: dict) -> dict:
    """O Windows dá coordenadas sem dizer a cidade. O IP diz a cidade: se os dois
    concordam, junta. Se o IP está longe (VPN), ele não serve."""
    ok, by_ip = _source_ip()
    if ok and _haversine_m(loc["lat"], loc["lon"], by_ip["lat"], by_ip["lon"]) < 40_000:
        return {**loc, **{k: by_ip[k] for k in ("city", "region", "country", "timezone")}}
    return loc


def _fetch(with_city: bool = True) -> tuple[bool, "dict | str"]:
    """Melhor fonte disponível: manual > windows > ip."""
    errors: list[str] = []
    for fn in (_source_manual, _source_windows, _source_ip):
        ok, data = fn()
        if ok:
            if with_city and data["source"] == "windows":
                data = _name_the_city(data)
            _store(data)
            return True, data
        errors.append(data)
    return False, "; ".join(errors)


def _where() -> tuple[bool, "dict | str"]:
    """Onde estamos, sem consultar de novo o que acabou de ser consultado."""
    ok, data = _source_manual()
    if ok:
        return True, data
    recent = _cached()
    return (True, recent) if recent else _fetch()


# ─── Util ───────────────────────────────────────────────────────────────────


def _haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    R = 6_371_000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * R * math.asin(math.sqrt(a))


def _fmt(loc: dict) -> dict:
    out = {
        "lat": round(loc["lat"], 5),
        "lon": round(loc["lon"], 5),
        "city": loc.get("city") or None,
        "region": loc.get("region") or None,
        "country": loc.get("country") or None,
        "timezone": loc.get("timezone") or None,
        "name": loc.get("name") or None,
        "accuracy_km": round(float(loc.get("accuracy_km") or 0), 2) or None,
        "source": loc.get("source"),
    }
    return {k: v for k, v in out.items() if v is not None}


# ─── Watch ──────────────────────────────────────────────────────────────────

_watch_lock = threading.Lock()
_watch_thread: Optional[threading.Thread] = None
_watch_stop: Optional[threading.Event] = None


def _safe_say(player, message: str) -> None:
    if player is None:
        return
    try:
        if hasattr(player, "request_say"):
            player.request_say(message)
            return
    except Exception:
        pass
    try:
        player.write_log(f"JARVIS: {message}")
    except Exception:
        pass


def _watch_loop(
    stop: threading.Event, player, threshold_m: float, cooldown_s: float, max_s: float
) -> None:
    last_pos: Optional[dict] = None
    last_notify_at = 0.0
    t0 = time.monotonic()

    while not stop.is_set():
        if time.monotonic() - t0 > max_s:
            _safe_say(player, "Acompanhamento de localização encerrado.")
            break

        ok, data = _fetch(with_city=False)
        if ok:
            # A fonte trocou no meio (o Windows falhou e veio o IP): a diferença
            # entre as duas não é o computador andando.
            if last_pos is None or last_pos["source"] != data["source"]:
                last_pos = data
                last_notify_at = time.monotonic()
            else:
                dist = _haversine_m(
                    last_pos["lat"], last_pos["lon"], data["lat"], data["lon"]
                )
                since = time.monotonic() - last_notify_at
                # Menos que a margem de erro das duas leituras não é movimento.
                margin = 1000 * (last_pos["accuracy_km"] + data["accuracy_km"])
                if dist >= max(threshold_m, margin) and since >= cooldown_s:
                    label = (
                        data.get("city") or f"({data['lat']:.4f}, {data['lon']:.4f})"
                    )
                    _safe_say(player, f"Este computador se moveu. Agora em {label}.")
                    last_pos = data
                    last_notify_at = time.monotonic()

        # Polling depende da fonte que respondeu por último.
        with _cache_lock:
            src = (_last_known or {}).get("source", "ip")
        wait = _POLL.get(src, 60)
        if stop.wait(wait):
            break


# ─── run ────────────────────────────────────────────────────────────────────


def run(parameters: dict, player=None, session_memory=None) -> str:
    global _watch_thread, _watch_stop

    action = str(parameters.get("action") or "current").strip().lower()

    if action == "current":
        ok, cached = _where()
        if not ok:
            return failed("pc_location", cached)

        facts = _fmt(cached)
        facts["pc_clock"] = datetime.now().strftime("%H:%M")

        near = _coordinates(parameters.get("near_lat"), parameters.get("near_lon"))
        near_name = " ".join(str(parameters.get("near_name") or "").split())[:80]
        if near is None and near_name:
            places, why = _geocode(near_name)
            if not places:
                return failed("pc_location", why, **facts)
            near, near_name = (places[0]["lat"], places[0]["lon"]), _place(places[0])
        if near is not None:
            d = _haversine_m(cached["lat"], cached["lon"], *near)
            facts["distance_m"] = round(d)
            facts["distance_km"] = round(d / 1000.0, 2)
            facts["distance_is"] = "linha reta, não o caminho pela estrada"
            facts["near"] = near_name or None

        if player:
            try:
                label = (
                    facts.get("name")
                    or facts.get("city")
                    or f"{facts['lat']:.3f},{facts['lon']:.3f}"
                )
                player.write_log(f"JARVIS: PC em {label} (fonte={facts['source']})")
            except Exception:
                pass

        return done("pc_location", **facts)

    if action == "set_manual":
        name = " ".join(str(parameters.get("manual_name") or "").split())[:80]
        given = (parameters.get("manual_lat"), parameters.get("manual_lon"))
        spot = _coordinates(*given)
        if spot is not None:
            # A região, o país e o fuso do lugar anterior não são os deste.
            place = {"lat": spot[0], "lon": spot[1], "city": name, "region": "",
                     "country": "", "timezone": "", "accuracy_km": 0.0}
        elif any(v is not None for v in given):
            return failed("pc_location", "essas coordenadas não são válidas")
        elif not name:
            return ask("pc_location", "em que cidade este computador está?")
        else:
            places, why = _geocode(name)
            if not places:
                return failed("pc_location", why)
            chosen = _choose(places, name)
            if chosen is None:
                return ask("pc_location", "há mais de um lugar com esse nome; qual deles?",
                           options="; ".join(map(_place, places)))
            place = {**chosen, "accuracy_km": 10.0}
            place.pop("people")

        cfg = _load_config()
        cfg.update(place)
        cfg.update(manual=True, name=name,
                   updated_at=datetime.now(timezone.utc).isoformat())
        try:
            _save_config(cfg)
        except Exception as e:
            return failed("pc_location", f"não consegui salvar config: {e}")

        return done(
            "pc_location",
            action="set_manual",
            lat=round(cfg["lat"], 5),
            lon=round(cfg["lon"], 5),
            place=_place(cfg) or None,
            note="config salvo; localização manual passa a ser a fonte primária",
        )

    if action == "clear_manual":
        cfg = _load_config()
        if not cfg.get("manual"):
            return done(
                "pc_location",
                action="clear_manual",
                note="não havia manual configurado",
            )
        cfg["manual"] = False
        try:
            _save_config(cfg)
        except Exception as e:
            return failed("pc_location", f"não consegui salvar config: {e}")
        return done(
            "pc_location",
            action="clear_manual",
            note="manual desativado; volta a usar windows/ip",
        )

    if action == "watch":
        with _watch_lock:
            if _watch_thread is not None and _watch_thread.is_alive():
                return failed(
                    "pc_location",
                    "já existe um acompanhamento ativo — use action='stop' primeiro",
                )

            try:
                duration_min = int(
                    parameters.get("duration_minutes", _WATCH_DEFAULT_MIN)
                )
            except (TypeError, ValueError):
                duration_min = _WATCH_DEFAULT_MIN
            duration_min = max(1, min(duration_min, _WATCH_MAX_MIN))

            try:
                threshold_m = float(
                    parameters.get("move_threshold_meters", _WATCH_DEFAULT_THRESHOLD_M)
                )
            except (TypeError, ValueError):
                threshold_m = float(_WATCH_DEFAULT_THRESHOLD_M)

            ok, baseline = _fetch()
            if not ok:
                return failed("pc_location", baseline)

            if baseline.get("source") == "manual":
                return failed(
                    "pc_location",
                    "watch não faz sentido com localização manual — "
                    "ela nunca muda. Use clear_manual ou confie no "
                    "Windows/IP primeiro.",
                )

            _watch_stop = threading.Event()
            _watch_thread = threading.Thread(
                target=_watch_loop,
                args=(
                    _watch_stop,
                    player,
                    threshold_m,
                    _WATCH_COOLDOWN_MIN * 60,
                    duration_min * 60,
                ),
                daemon=True,
                name="pc-location-watch",
            )
            _watch_thread.start()

        return started(
            "pc_location",
            duration_min=duration_min,
            threshold_m=int(threshold_m),
            source=baseline.get("source"),
            accuracy_km=round(float(baseline.get("accuracy_km") or 0), 2),
            note="avisos chegam quando o PC mudar de posição",
        )

    if action == "stop":
        with _watch_lock:
            t, s = _watch_thread, _watch_stop
            _watch_thread, _watch_stop = None, None
        if t is None or not t.is_alive():
            return done("pc_location", action="stop", note="nada para parar")
        if s is not None:
            s.set()
        t.join(timeout=3.0)
        return done("pc_location", action="stop", note="acompanhamento encerrado")

    return failed("pc_location", f"ação desconhecida: {action}")
