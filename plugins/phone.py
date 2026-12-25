"""
phone.py — o celular conectado ao painel.

"manda uma notificação pro meu celular", "manda esse PDF pro meu celular",
"quanto tem de bateria no celular?", "desconecta os celulares".

Substitui o jarvis_bridge.py, que abria um segundo servidor, com pareamento
próprio, para fazer isto. A conexão agora é uma só, a do painel
(dashboard/server.py), e quem pareia é o botão Acesso Remoto do HUD.
"""

from __future__ import annotations

import os
from pathlib import Path

from core.outcome import ask, done, failed, unverified

PLUGIN = {
    "name": "phone",
    "description": (
        "Fala com o celular do usuário. action='notify' envia uma notificação "
        "('me avisa no celular', 'manda pro meu celular'); 'send_file' põe um "
        "arquivo do PC no celular ('manda o boleto pro meu celular'); 'status' diz quais "
        "celulares estão pareados, se estão com o painel aberto e a bateria; "
        "'disconnect' esquece todos os celulares ('perdi o celular', "
        "'desconecta os celulares'). NÃO use para mandar mensagem a outra "
        "pessoa (use send_message)."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "enum": ["notify", "send_file", "status", "disconnect"],
                "description": "notify, send_file, status ou disconnect.",
            },
            "message": {
                "type": "STRING",
                "description": (
                    "Texto da notificação, no idioma do usuário (action='notify')."
                ),
            },
            "file": {
                "type": "STRING",
                "description": (
                    "Em send_file: o caminho do arquivo, ou o nome dele se estiver "
                    "na Área de Trabalho, em Downloads ou em Documentos."
                ),
            },
        },
        "required": ["action"],
    },
    "tier": "extra",
    "brief": "Notifica o celular do usuário, manda arquivos e diz a bateria dele.",
}

_PAIR = "nenhum celular pareado. O usuário pareia no botão Acesso Remoto do HUD"


def _notify(dashboard, message: str) -> str:
    if not message:
        return failed("phone", "a notificação está sem texto")
    if not dashboard.phones():
        return failed("phone", _PAIR)
    sent = dashboard.notify(message)
    errors = ", ".join(sent["errors"]) or None
    if sent["pushed"]:
        return done("phone", accepted_by_push_service=sent["pushed"], errors=errors)
    if sent["open_pages"]:
        return done("phone", shown_in_open_app=True, errors=errors)
    if errors:
        return failed("phone", f"o serviço de notificação recusou: {errors}")
    return failed(
        "phone",
        "o painel está fechado no celular e as notificações não foram ativadas. "
        "Elas são ativadas no menu do painel, no celular",
    )


def _find_file(wanted: str) -> list[Path]:
    """O arquivo pedido, ou os que têm esse nome nas pastas de sempre."""
    from actions.file_controller import _resolve_path

    path = _resolve_path(wanted)
    if path.is_absolute():
        return [path] if path.is_file() else []
    name = Path(wanted).name.lower()
    if not name:
        return []
    # Com o OneDrive ligado, a Área de Trabalho que a pessoa vê é a de dentro dele.
    cloud = Path(os.environ.get("OneDrive") or Path.home() / "OneDrive")
    folders = [_resolve_path(f) for f in ("desktop", "downloads", "documents")]
    folders += [cloud / f for f in ("Desktop", "Área de Trabalho", "Documents", "Documentos")]
    found = []
    for folder in folders:
        try:
            found += [f for f in folder.iterdir()
                      if f.is_file() and name in (f.name.lower(), f.stem.lower())]
        except OSError:
            continue
    return found


def _is_private(path: Path) -> bool:
    """As chaves e a memória do JARVIS, e as senhas do sistema. O arquivo passa a
    ficar disponível para todo celular pareado, e isso não é para lá."""
    root = Path(__file__).resolve().parent.parent
    path = path.resolve()
    return (any(path.is_relative_to(root / d) for d in ("config", "memory", "_backup"))
            or bool({".ssh", ".aws", ".gnupg"} & {p.lower() for p in path.parts})
            or path.name.lower().startswith(".env"))


def _send_file(dashboard, wanted: str) -> str:
    if not wanted:
        return ask("phone", "qual arquivo?")
    if not dashboard.phones():
        return failed("phone", _PAIR)
    found = _find_file(wanted)
    if not found:
        return failed("phone", "não achei esse arquivo. Dê o caminho completo", file=wanted)
    if len(found) > 1:
        return ask("phone", "há mais de um arquivo com esse nome; qual deles?",
                   options="; ".join(map(str, found[:6])))
    path = found[0]
    if _is_private(path):
        return failed("phone", "esse arquivo guarda chaves ou dados particulares; "
                      "não mando para o celular")
    try:
        sent = dashboard.share_file(path)
    except (OSError, ValueError) as e:
        return failed("phone", f"não consegui preparar o arquivo: {e}", file=path.name)
    facts = {"file": path.name, "size_mb": round(os.path.getsize(path) / 1e6, 1)}
    if sent["open_pages"]:
        return done("phone", **facts, waiting_in="painel aberto no celular, com botão Baixar")
    return done("phone", **facts, notified=bool(sent["pushed"]),
                waiting_in="o painel mostra o arquivo quando o usuário abrir no celular")


def run(parameters: dict, player=None, session_memory=None) -> str:
    from dashboard.server import active

    dashboard = active()
    if dashboard is None:
        return failed("phone", "o painel do celular não está rodando")

    action = str(parameters.get("action") or "").strip().lower()
    if action == "notify":
        return _notify(dashboard, str(parameters.get("message") or "").strip())
    if action == "send_file":
        return _send_file(dashboard, str(parameters.get("file") or "").strip())
    if action == "disconnect":
        try:
            return done("phone", disconnected=dashboard.disconnect_phones())
        except Exception as e:
            return unverified("phone", f"não deu para confirmar: {type(e).__name__}")
    if action == "status":
        phones = dashboard.phones()
        if not phones:
            return failed("phone", _PAIR)
        return done(
            "phone",
            phones="; ".join(
                f"{p['name']}: {'painel aberto' if p['online'] else 'painel fechado'}, "
                + ("bateria desconhecida" if p["battery"] is None
                   else f"bateria {p['battery']}%{' carregando' if p['charging'] else ''}")
                for p in phones
            ),
        )
    return failed("phone", "ação desconhecida: use notify, send_file, status ou disconnect")
