"""
network_plugin.py — estado da rede e IPs deste computador (ferramenta network_info).

COMO DECIDE SE HÁ INTERNET
    Vários endereços ao mesmo tempo, e o primeiro que responde resolve. Em fila,
    um endereço que não responde gastava o prazo inteiro e os outros nem eram
    tentados: dava "sem internet" com internet.

QUANDO NÃO HÁ, DIZ ONDE PAROU
    Placa de rede → roteador → internet por número → internet por nome. O último
    degrau que funciona aponta o culpado: cabo ou Wi-Fi, roteador, operadora ou
    DNS. É a resposta para "por que a internet caiu?".
"""

from __future__ import annotations

import platform
import queue
import re
import socket
import subprocess
import threading
import time
from typing import Callable

from core.outcome import done, failed, unverified

_OS = platform.system()

PLUGIN = {
    "name": "network_info",
    "description": (
        "Reporta o estado da rede deste computador: se há internet, a latência, "
        "o IP local (LAN) e o IP público. Sem internet, diz onde está o problema "
        "(Wi-Fi ou cabo, roteador, operadora ou DNS). Use quando o usuário "
        "perguntar 'tem internet?', 'qual meu IP?', 'qual meu IP público?', "
        "'estou conectado?', 'por que a internet caiu?', 'em que Wi-Fi estou?'. "
        "NÃO mede velocidade de download nem configura Wi-Fi (use "
        "computer_settings)."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "check_connectivity": {
                "type": "BOOLEAN",
                "description": "Verificar se há internet (padrão true).",
            },
            "include_public_ip": {
                "type": "BOOLEAN",
                "description": "Incluir IP público (padrão true).",
            },
            "include_local_ip": {
                "type": "BOOLEAN",
                "description": "Incluir IP local (padrão true).",
            },
            "include_wifi": {
                "type": "BOOLEAN",
                "description": "Incluir nome e sinal do Wi-Fi. Só se perguntarem dele.",
            },
        },
        "required": [],
    },
    "behavior": "BLOCKING",
    "tier": "core",
    "brief": "Rede e IPs.",
}

# google.com é bloqueado em alguns países; por isso mais de um.
_SITES = ("https://www.google.com", "https://www.cloudflare.com", "https://www.microsoft.com")
_NUMBERS = (("1.1.1.1", 443), ("8.8.8.8", 443), ("9.9.9.9", 443))
_PUBLIC_IP_URLS = (
    "https://api.ipify.org",
    "https://ipv4.icanhazip.com",
    "https://checkip.amazonaws.com",
)
_IPV4 = re.compile(r"\d{1,3}(?:\.\d{1,3}){3}")


def _first(tasks: list[Callable], timeout: float):
    """Tudo ao mesmo tempo; o primeiro resultado que preste, ou None. Quem ainda
    não respondeu é deixado para trás, sem fazer ninguém esperar."""
    answers: queue.Queue = queue.Queue()

    def _work(task):
        try:
            answers.put(task())
        except Exception:
            answers.put(None)

    for task in tasks:
        threading.Thread(target=_work, args=(task,), daemon=True).start()
    deadline = time.monotonic() + timeout
    for _ in tasks:
        try:
            value = answers.get(timeout=max(0.01, deadline - time.monotonic()))
        except queue.Empty:
            return None
        if value:
            return value
    return None


def _site(url: str) -> bool:
    import requests

    # Um roteador que pede login responde no lugar do site, mas não consegue
    # assinar o certificado dele: chegar aqui por HTTPS é internet de verdade.
    return requests.head(url, timeout=4).status_code < 500


def _reach(address: tuple[str, int]) -> float:
    """Tempo de ida e volta até um endereço, em ms, sem usar DNS."""
    began = time.perf_counter()
    with socket.create_connection(address, timeout=2.5):
        return max(0.1, (time.perf_counter() - began) * 1000)


def _check_internet(timeout: float = 5) -> bool:
    return bool(_first([lambda u=u: _site(u) for u in _SITES], timeout))


def _latency() -> float | None:
    return _first([lambda a=a: _reach(a) for a in _NUMBERS], 3)


def _get_local_ip() -> tuple[bool, str]:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        # UDP — connect() só roteia, não envia pacote.
        s.connect(("8.8.8.8", 1))
        return True, s.getsockname()[0]
    except OSError as e:
        return False, f"sem rota de saída: {e}"
    finally:
        s.close()


def _public_ip(url: str) -> str:
    import requests

    text = requests.get(url, timeout=4).text.strip()
    return text if _IPV4.fullmatch(text) else ""


def _get_public_ip(timeout: float = 5) -> tuple[bool, str]:
    ip = _first([lambda u=u: _public_ip(u) for u in _PUBLIC_IP_URLS], timeout)
    return (True, ip) if ip else (False, "todos os serviços de IP falharam")


# ── onde parou ────────────────────────────────────────────────────────────────


def _command(*args: str, timeout: float = 4) -> str:
    # "oem" é a página de código do console do Windows; sem isso, um Wi-Fi
    # chamado "Família" chega estragado.
    try:
        return subprocess.run(
            args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, timeout=timeout, errors="replace",
            encoding="oem" if _OS == "Windows" else "utf-8",
            **({"creationflags": subprocess.CREATE_NO_WINDOW} if _OS == "Windows" else {}),
        ).stdout or ""
    except Exception:
        return ""


def _gateway() -> str:
    """O endereço do roteador, ou ''. Só números: igual em qualquer idioma."""
    if _OS == "Windows":
        routes = re.findall(
            r"^\s*0\.0\.0\.0\s+0\.0\.0\.0\s+(\d[\d.]+)\s+\d[\d.]+\s+(\d+)\s*$",
            _command("route", "print", "-4", "0.0.0.0"), re.M)
        return min(routes, key=lambda r: int(r[1]))[0] if routes else ""
    if _OS == "Darwin":
        found = re.search(r"gateway:\s*(\d[\d.]+)", _command("route", "-n", "get", "default"))
    else:
        found = re.search(r"default via (\d[\d.]+)", _command("ip", "route", "show", "default"))
    return found.group(1) if found else ""


def _answers(ip: str) -> bool:
    """O aparelho responde? Uma porta fechada também é resposta."""
    flags = ("-n", "1", "-w", "1000") if _OS == "Windows" else ("-c", "1", "-W", "1")
    # O ping do Windows devolve sucesso até para "host inacessível"; só uma
    # resposta de verdade traz o TTL.
    if re.search(r"ttl[=\s]*\d+", _command("ping", *flags, ip), re.I):
        return True
    for port in (80, 443, 53):
        try:
            with socket.create_connection((ip, port), timeout=1):
                return True
        except ConnectionRefusedError:
            return True
        except OSError:
            continue
    return False


def _diagnose() -> str:
    router = _gateway()
    if not router:
        return ("este computador não está em nenhuma rede: Wi-Fi desligado ou "
                "desconectado, ou cabo solto")
    if _latency():
        return ("a conexão funciona, mas os sites não abrem pelo nome: problema de "
                "DNS, de VPN ou de um Wi-Fi que pede login no navegador")
    if _answers(router):
        return (f"o roteador ({router}) responde, mas a internet não chega nele: "
                "problema do modem ou da operadora")
    return (f"o roteador ({router}) não responde: ele travou ou o sinal está ruim; "
            "vale desligar e ligar o roteador")


def _wifi() -> str | None:
    """'nome (sinal 89%, 5 GHz)'. Os números e a palavra SSID não são traduzidos."""
    if _OS != "Windows":
        return _command("iwgetid", "-r").strip() or None
    text = _command("netsh", "wlan", "show", "interfaces")
    name = re.search(r"^\s*SSID\s*:\s*(\S.*?)\s*$", text, re.M)
    if not name:
        return None
    signal = re.search(r"(\d{1,3})\s*%", text)
    band = re.search(r"(\d(?:[.,]\d)?\s*GHz)", text)
    extra = ", ".join(x for x in (f"sinal {signal.group(1)}%" if signal else "",
                                  band.group(1) if band else "") if x)
    return name.group(1)[:40] + (f" ({extra})" if extra else "")


def run(parameters: dict, player=None, session_memory=None) -> str:
    want_conn = parameters.get("check_connectivity", True)
    want_public = parameters.get("include_public_ip", True)
    want_local = parameters.get("include_local_ip", True)
    want_wifi = parameters.get("include_wifi") is True

    jobs: dict[str, Callable] = {}
    if want_conn:
        jobs["connected"], jobs["latency"] = _check_internet, _latency
    if want_public:
        jobs["public"] = _get_public_ip
    if want_wifi:
        jobs["wifi"] = _wifi
    results: dict = {}
    threads = [threading.Thread(target=lambda k=k, f=f: results.__setitem__(k, f()), daemon=True)
               for k, f in jobs.items()]
    for t in threads:
        t.start()

    out: dict = {}
    errors: list[str] = []
    if want_local:
        ok, detail = _get_local_ip()
        if ok:
            out["local_ip"] = detail
        else:
            errors.append(f"IP local: {detail}")
    deadline = time.monotonic() + 8
    for t in threads:
        t.join(max(0.0, deadline - time.monotonic()))

    if want_conn:
        out["connected"] = bool(results.get("connected"))
        if not out["connected"]:
            # Isto é uma resposta, e certa: não é "não consegui conferir".
            out["problem"] = _diagnose()
            errors = []
        elif results.get("latency"):
            out["latency_ms"] = round(results["latency"])
    if want_public and out.get("connected") is not False:
        ok, detail = results.get("public") or (False, "sem resposta")
        if ok:
            out["public_ip"] = detail
        else:
            errors.append(f"IP público: {detail}")
    if want_wifi:
        out["wifi"] = results.get("wifi") or "nenhum (cabo, ou o Windows não informou)"

    if player:
        try:
            status = {True: "online", False: "offline"}.get(out.get("connected"), "não testada")
            player.write_log(
                f"JARVIS: rede — {status}, "
                f"local={out.get('local_ip', '?')}, "
                f"público={out.get('public_ip', '?')}"
            )
        except Exception:
            pass

    if out and not errors:
        return done("network_info", **out)
    if out:
        return unverified("network_info", f"parcial: {'; '.join(errors)}", **out)
    return failed("network_info", "; ".join(errors) or "nada foi medido")
