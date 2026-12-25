"""
network_scanner.py — Mapeia os dispositivos conectados na rede local.

COMO FUNCIONA
    Para falar com um vizinho de rede, o sistema primeiro pergunta "quem é o dono
    deste IP?" (ARP), e todo aparelho ligado responde, inclusive celular e PC com
    firewall, que ignoram ping. Então basta mandar um pacote vazio para cada
    endereço e ler a tabela que o próprio sistema montou.

    Antes eram 254 comandos `ping`: mais lento, pesado, e só achava quem responde
    a ping. Ele continua como plano B, para quando a tabela vier vazia.

NOMES E NOVIDADES
    "esse 192.168.18.20 é a TV da sala" guarda o nome pelo endereço físico (MAC),
    então ele vale mesmo se o IP mudar. A partir da segunda varredura, quem nunca
    apareceu vem marcado como novo. Fica em config/network_devices.json.

    Celulares inventam um MAC para cada rede, para não serem rastreados. O
    próprio endereço denuncia isso, e é uma boa pista de que é um celular.

SEGURANÇA
    Só redes privadas, sem procurar portas abertas e sem privilégio de
    administrador.
"""

from __future__ import annotations

import concurrent.futures
import ipaddress
import json
import os
import platform
import re
import socket
import subprocess
import sys
import threading
import time
from datetime import date
from pathlib import Path

from core.outcome import ask, done, failed

_OS = platform.system()

if getattr(sys, "frozen", False):
    _BASE = Path(sys.executable).parent
else:
    _BASE = Path(__file__).resolve().parent.parent

_BOOK = _BASE / "config" / "network_devices.json"
_lock = threading.Lock()

PLUGIN = {
    "name": "network_scanner",
    "description": (
        "Escaneia a rede local (Wi-Fi ou cabo) e retorna a lista de "
        "dispositivos conectados, incluindo IP, MAC address e hostname, e "
        "aponta os que nunca tinham aparecido. "
        "Use quando o usuário perguntar 'quais dispositivos estão na minha "
        "rede?', 'quem está conectado no Wi-Fi?', 'tem alguém novo no meu "
        "Wi-Fi?', 'qual o IP da impressora?', 'lista os IPs da rede'. "
        "action='name' guarda o nome de um aparelho ('esse 192.168.0.20 é a TV "
        "da sala'). NÃO use para escanear a internet ou testar velocidade de "
        "conexão."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "enum": ["scan", "name"],
                "description": "scan (padrão) ou name.",
            },
            "subnet": {
                "type": "STRING",
                "description": (
                    "Opcional. Forçar o escaneamento de uma sub-rede específica "
                    "(ex: '192.168.1.0/24'). Se omitido, descobre automaticamente."
                ),
            },
            "device": {
                "type": "STRING",
                "description": "Em name: o IP ou o MAC do aparelho, visto numa varredura.",
            },
            "name": {
                "type": "STRING",
                "description": "Em name: como chamar o aparelho.",
            },
        },
        "required": [],
    },
    "behavior": "NON_BLOCKING",
    "scheduling": "WHEN_IDLE",
    "tier": "extra",
    "brief": "Lista IPs e dispositivos da rede local.",
}

_MAC = re.compile(r"(?<![0-9a-f:-])[0-9a-f]{1,2}(?:[:-][0-9a-f]{1,2}){5}(?![0-9a-f:-])", re.I)
_IP = re.compile(r"(?<![\d.])\d{1,3}(?:\.\d{1,3}){3}(?![\d.])")


def _hidden() -> dict:
    return {"creationflags": subprocess.CREATE_NO_WINDOW} if _OS == "Windows" else {}


# ── em que rede estamos ───────────────────────────────────────────────────────


def _local() -> tuple[str, str, str]:
    """(IP deste PC, rede, MAC deste PC). A rede é a de verdade, pela máscara da
    placa, até 256 endereços; sem ela, os 256 em volta do IP."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))  # UDP: escolhe a rota, não envia nada
        ip = s.getsockname()[0]
    except OSError:
        return "", "", ""
    finally:
        s.close()
    prefix, mac = 24, ""
    try:
        import psutil

        for addresses in psutil.net_if_addrs().values():
            mine = [a for a in addresses if a.address == ip and a.netmask]
            if mine:
                prefix = max(24, ipaddress.IPv4Network(f"0.0.0.0/{mine[0].netmask}").prefixlen)
                mac = next((_clean_mac(a.address) for a in addresses
                            if a.family == psutil.AF_LINK), "")
    except Exception as e:
        print(f"[network_scanner] máscara: {e}")
    return ip, str(ipaddress.IPv4Network(f"{ip}/{prefix}", strict=False)), mac


def _clean_mac(text: str) -> str:
    return ":".join(p.zfill(2) for p in re.split("[:-]", text)).upper()


def _is_private_mac(mac: str) -> bool:
    """MAC inventado pelo aparelho: o segundo bit do primeiro byte está ligado."""
    return bool(mac) and bool(int(mac[:2], 16) & 0b10)


# ── quem responde ─────────────────────────────────────────────────────────────


def _knock(hosts: list[str], source: str) -> None:
    """Um pacote vazio para cada endereço. Ninguém precisa responder a ele: o
    que interessa é a pergunta que o sistema faz antes de enviá-lo."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            s.bind((source, 0))
        except OSError:
            pass
        for i, ip in enumerate(hosts, 1):
            try:
                s.sendto(b"", (ip, 9))  # 9 é a porta "discard"
            except OSError:
                pass
            if i % 32 == 0:
                time.sleep(0.05)


def _get_arp_table() -> dict[str, str]:
    """{IP: MAC} do que o sistema sabe agora."""
    commands = {"Windows": [["arp", "-a"]], "Darwin": [["arp", "-an"]]}.get(
        _OS, [["ip", "neigh"], ["arp", "-an"]])
    for cmd in commands:
        try:
            text = subprocess.run(
                cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, timeout=5, encoding="ascii",
                errors="replace", **_hidden()).stdout
        except (OSError, subprocess.SubprocessError) as e:
            print(f"[network_scanner] {cmd[0]}: {type(e).__name__}")
            continue
        table = {}
        for line in text.splitlines():
            ip, mac = _IP.search(line), _MAC.search(line)
            if ip and mac:
                clean = _clean_mac(mac.group(0))
                # Zerado é "ninguém respondeu"; bit 0 ligado é grupo, não aparelho.
                if clean != "00:00:00:00:00:00" and not int(clean[:2], 16) & 1:
                    table[ip.group(0)] = clean
        return table
    return {}


def _ping_host(ip: str) -> bool:
    flags = ("-n", "1", "-w", "300") if _OS == "Windows" else ("-c", "1", "-W", "1")
    try:
        text = subprocess.run(
            ["ping", *flags, ip], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, timeout=2.5, encoding="ascii", errors="replace",
            **_hidden()).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    # O ping do Windows devolve sucesso para "host de destino inacessível".
    return bool(re.search(r"ttl[=\s]*\d+", text, re.I))


def _find(network: ipaddress.IPv4Network, local_ip: str) -> dict[str, str]:
    """{IP: MAC ou ''} de quem está na rede."""
    hosts = [str(ip) for ip in network.hosts() if str(ip) != local_ip]
    inside = {}
    if ipaddress.IPv4Address(local_ip) in network:
        _knock(hosts, local_ip)
        time.sleep(1.2)
        _knock(hosts, local_ip)  # celular dormindo costuma perder a primeira
        time.sleep(1.3)
        wanted = set(hosts)
        inside = {ip: mac for ip, mac in _get_arp_table().items() if ip in wanted}
    if inside:
        return inside
    with concurrent.futures.ThreadPoolExecutor(max_workers=32) as pool:
        alive = [ip for ip, ok in zip(hosts, pool.map(_ping_host, hosts)) if ok]
    table = _get_arp_table() if alive else {}
    return {ip: table.get(ip, "") for ip in alive}


def _hostnames(ips: list[str], timeout: float = 3.0) -> dict[str, str]:
    """Os nomes que derem para saber no prazo. O Windows pode levar mais de 4 s
    por aparelho sem nome, e antes era um de cada vez."""
    names: dict[str, str] = {}

    def _ask(ip: str) -> None:
        try:
            # O nome vem do aparelho, que pode dizer o que quiser: só letras,
            # números, traço e sublinhado, e curto.
            raw = socket.gethostbyaddr(ip)[0].split(".")[0]
            clean = re.sub(r"[^\w-]", "", raw)[:32]
            if clean and not clean.isdigit():
                names[ip] = clean
        except OSError:
            pass

    threads = [threading.Thread(target=_ask, args=(ip,), daemon=True) for ip in ips]
    for t in threads:
        t.start()
    deadline = time.monotonic() + timeout
    for t in threads:
        t.join(max(0.0, deadline - time.monotonic()))
    return dict(names)


def _router() -> str:
    try:
        from plugins.network_plugin import _gateway

        return _gateway()
    except Exception:
        return ""


# ── caderno de aparelhos ──────────────────────────────────────────────────────


def _load_book() -> dict:
    """{MAC: {"name", "first_seen", "last_seen", "ip"}}. Levanta ValueError se o
    arquivo existir e não der para ler: começar um novo apagaria os nomes."""
    try:
        book = json.loads(_BOOK.read_text(encoding="utf-8"))
        return {k: v for k, v in book.items() if isinstance(v, dict)}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, AttributeError) as e:
        raise ValueError("config/network_devices.json está ilegível") from e


def _save_book(book: dict) -> None:
    _BOOK.parent.mkdir(parents=True, exist_ok=True)
    tmp = _BOOK.with_name(_BOOK.name + ".tmp")
    tmp.write_text(json.dumps(book, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, _BOOK)


def _remember(found: dict[str, str]) -> tuple[dict, set[str]]:
    """Anota quem apareceu. (caderno, MACs vistos pela primeira vez)."""
    today = date.today().isoformat()
    with _lock:
        try:
            book = _load_book()
        except ValueError as e:
            print(f"[network_scanner] {e}")
            return {}, set()
        # Na primeira varredura todos seriam "novos", o que não diz nada.
        new = {mac for mac in found.values() if mac and mac not in book} if book else set()
        for ip, mac in found.items():
            if mac:
                entry = book.setdefault(mac, {"first_seen": today})
                entry.update(last_seen=today, ip=ip)
        try:
            _save_book(book)
        except OSError as e:
            print(f"[network_scanner] não salvei os aparelhos: {e}")
    return book, new


def _name_device(parameters: dict) -> str:
    device = str(parameters.get("device") or "").strip()
    name = " ".join(str(parameters.get("name") or "").split())[:40]
    if not device or not name:
        return ask("network_scanner", "qual aparelho (IP) e que nome dar a ele?")
    with _lock:
        try:
            book = _load_book()
        except ValueError as e:
            return failed("network_scanner", str(e))
        if _MAC.fullmatch(device):
            found = [_clean_mac(device)]
        else:
            # O mesmo IP pode ter sido de outro aparelho antes: vale o mais recente.
            found = sorted((m for m, e in book.items() if e.get("ip") == device),
                           key=lambda m: book[m].get("last_seen", ""))[-1:]
        if not found or found[0] not in book:
            return failed("network_scanner",
                          "esse aparelho não apareceu em nenhuma varredura; faça uma antes",
                          device=device)
        book[found[0]]["name"] = name
        try:
            _save_book(book)
        except OSError as e:
            return failed("network_scanner", f"não consegui salvar: {e}")
    return done("network_scanner", device=device, named=name)


def run(parameters: dict, player=None, session_memory=None) -> str:
    if str(parameters.get("action") or "scan").strip().lower() == "name":
        return _name_device(parameters)

    local_ip, auto_subnet, my_mac = _local()
    target = str(parameters.get("subnet") or "").strip() or auto_subnet
    if not target or not local_ip:
        return failed("network_scanner", "Não consegui detectar a rede local.")
    try:
        network = ipaddress.IPv4Network(target, strict=False)
    except ValueError:
        return failed("network_scanner", f"Sub-rede inválida: {target}")
    if not network.is_private:
        return failed("network_scanner", "só dá para varrer a rede local, não a internet")
    if network.num_addresses > 256:
        return failed("network_scanner", "rede grande demais: são no máximo 256 endereços "
                      "por vez (ex: 192.168.1.0/24)")

    if player:
        try:
            player.write_log(f"JARVIS: Escaneando rede {network}…")
        except Exception:
            pass

    found = _find(network, local_ip)
    # Sem ninguém além deste PC, não há o que anotar: a lista de "já vistos"
    # começaria vazia e todos pareceriam novos na próxima.
    book, new = _remember(found) if found else ({}, set())
    if ipaddress.IPv4Address(local_ip) in network:
        found.setdefault(local_ip, my_mac)
    names = _hostnames([ip for ip in found if ip != local_ip])
    router = _router()

    lines = []
    for ip in sorted(found, key=ipaddress.IPv4Address):
        mac = found[ip]
        known = book.get(mac, {}).get("name")
        what = [
            known or "",
            "este PC" if ip == local_ip else "",
            "roteador" if ip == router else "",
            f"hostname {names[ip]}" if ip in names else "",
            "MAC privado, provavelmente celular" if _is_private_mac(mac)
            and not known and ip != local_ip else "",
            "NOVO na rede" if mac in new else "",
        ]
        lines.append(f"{ip} = {', '.join(w for w in what if w) or 'sem nome'} "
                     f"[{mac or 'MAC desconhecido'}]")

    if player:
        try:
            player.write_log(f"JARVIS: Encontrei {len(lines)} dispositivos ativos.")
        except Exception:
            pass

    return done(
        "network_scanner",
        network=str(network),
        total_found=len(lines),
        new_devices=len(new) or None,
        devices="; ".join(lines) or "nenhum",
    )
