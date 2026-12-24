"""
dashboard/tailscale.py — um endereço HTTPS de verdade para o celular.

POR QUE PRECISA DISTO
    O navegador só libera microfone, notificação e instalação como app em HTTPS
    com certificado válido, e nenhuma autoridade assina um para 192.168.x.x. O
    Tailscale resolve pelo outro lado: dá ao PC um nome (`pc.rede.ts.net`), um
    certificado reconhecido para ele, e uma rede privada em que só entram os
    aparelhos da sua conta. De brinde, funciona fora de casa.

O QUE ESTE ARQUIVO FAZ
    Pergunta ao Tailscale qual é o nome do PC e pede para ele repassar
    https://<nome> para a porta do painel (`tailscale serve`). Nada disso é
    obrigatório: sem Tailscale, o painel continua no Wi-Fi como sempre foi.

O QUE ELE NUNCA FAZ
    Usar uma porta que já serve outra coisa, nem expor o painel na internet. O
    recurso que faz isso se chama Funnel; se a porta estiver com Funnel ligado,
    ela é pulada.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

DOWNLOAD_URL = "https://tailscale.com/download"
_PORTS = (443, 8443, 10000)


def _find_cli() -> str | None:
    found = shutil.which("tailscale")
    if found:
        return found
    if sys.platform == "win32":
        root = os.environ.get("ProgramFiles") or r"C:\Program Files"
        candidates = [Path(root) / "Tailscale" / "tailscale.exe"]
    elif sys.platform == "darwin":
        candidates = [Path("/Applications/Tailscale.app/Contents/MacOS/Tailscale")]
    else:
        candidates = []
    return next((str(c) for c in candidates if c.is_file()), None)


def _run(cli: str, *args: str, timeout: float = 10) -> tuple[int, str]:
    """(código, saída). Um comando que trava devolve o que já tinha impresso:
    é assim que o `serve` pede para ligar o HTTPS — imprime um link e espera."""
    flags = {}
    if sys.platform == "win32":
        flags["creationflags"] = subprocess.CREATE_NO_WINDOW
    try:
        r = subprocess.run(
            [cli, *args],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=timeout,
            **flags,
        )
        return r.returncode, r.stdout.decode("utf-8", "replace")
    except subprocess.TimeoutExpired as e:
        return -1, (e.stdout or b"").decode("utf-8", "replace")
    except OSError as e:
        return -1, str(e)


def _json(cli: str, *args: str) -> dict:
    code, out = _run(cli, *args)
    try:
        # Avisos de versão podem sair antes do JSON.
        data = json.loads(out[out.index("{") :]) if code == 0 else {}
    except ValueError:
        data = {}
    return data if isinstance(data, dict) else {}


def _pick_port(config: dict, host: str, target: str) -> tuple[int | None, bool]:
    """(porta, já configurada). Prefere a que já aponta para o painel; senão, a
    primeira livre."""
    tcp = config.get("TCP") or {}
    web = config.get("Web") or {}
    funnel = config.get("AllowFunnel") or {}
    free = None
    for port in _PORTS:
        name = f"{host}:{port}"
        if funnel.get(name):
            continue
        if str(port) not in tcp and name not in web:
            free = free or port
            continue
        handlers = (web.get(name) or {}).get("Handlers") or {}
        if (handlers.get("/") or {}).get("Proxy") == target:
            return port, True
    return free, False


def ensure(local_port: int, local_tls: bool = False) -> tuple[str, str]:
    """(url, "") com o painel publicado na rede privada, ou ("", o que falta)."""
    cli = _find_cli()
    if cli is None:
        return "", (
            "Para usar microfone, notificações e acesso fora de casa, instale o "
            "Tailscale no PC e no celular, com a mesma conta: tailscale.com/download"
        )

    status = _json(cli, "status", "--json")
    if status.get("BackendState") != "Running":
        return "", "O Tailscale está instalado, mas desconectado. Abra e entre na sua conta."
    host = str((status.get("Self") or {}).get("DNSName") or "").rstrip(".")
    if not host:
        return "", "O Tailscale não informou o nome deste PC. Ligue o MagicDNS no painel dele."

    target = f"{'https+insecure' if local_tls else 'http'}://127.0.0.1:{local_port}"
    port, ready = _pick_port(_json(cli, "serve", "status", "--json"), host, target)
    if port is None:
        return "", "As portas HTTPS do Tailscale neste PC já estão em uso por outro serviço."
    url = f"https://{host}" + ("" if port == 443 else f":{port}")
    if ready:
        return url, ""

    code, out = _run(cli, "serve", "--bg", f"--https={port}", target, timeout=20)
    if code == 0:
        return url, ""
    link = re.search(r"https://login\.tailscale\.com/\S+", out)
    if link:
        return "", f"Falta ligar o HTTPS do Tailscale, uma vez só. Abra no PC: {link.group(0)}"
    reason = next((l.strip() for l in reversed(out.splitlines()) if l.strip()), "sem resposta")
    return "", f"O Tailscale recusou publicar o painel: {reason[:160]}"
