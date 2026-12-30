"""
core/history.py — o que o JARVIS fez, quando, e se deu certo.

Uma linha por ação em memory/action_history.jsonl, só nesta máquina. Serve ao painel
do HUD (🎛 → HISTÓRICO) e à pergunta "o que você fez hoje?".

Nada aqui pode atrapalhar a ação que está sendo registrada: gravar é acrescentar uma
linha, e qualquer falha é engolida.
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
from pathlib import Path

if getattr(sys, "frozen", False):
    _BASE = Path(sys.executable).parent
else:
    _BASE = Path(__file__).resolve().parent.parent

PATH = _BASE / "memory" / "action_history.jsonl"
_KEEP = 500
_lock = threading.Lock()
_entries: list[dict] | None = None  # as mais antigas primeiro; lidas uma vez

OK, WAIT, UNSURE, FAIL = "ok", "wait", "unsure", "fail"

# Perguntas que o modelo faz a si mesmo. Registrar cada uma enterraria o resto.
_QUIET = {"recall_memory", "save_memory", "action_history", "system_status"}

_LABELS = {
    "open_app": "Abrir app",
    "computer_settings": "Ajuste do computador",
    "computer_control": "Mouse e teclado",
    "computer_use": "Tarefa na tela",
    "browser_control": "Navegador",
    "web_search": "Busca na web",
    "file_controller": "Arquivos",
    "file_processor": "Ler arquivo",
    "send_message": "Enviar mensagem",
    "reminder": "Lembrete",
    "code_helper": "Código",
    "dev_agent": "Criar projeto",
    "blender_modeler": "Modelo 3D",
    "screen_process": "Olhar a tela ou câmera",
    "screen_reader": "Ler a tela",
    "obsidian": "Obsidian",
    "phone": "Celular",
    "email": "E-mail",
    "routines": "Rotina",
    "smart_home": "Casa",
    "focus_mode": "Modo foco",
    "gesture_control": "Controle por gestos",
    "network_info": "Estado da rede",
    "network_scanner": "Aparelhos na rede",
    "pc_location": "Localização",
    "youtube_video": "YouTube",
    "video_player": "Vídeo",
    "weather_report": "Clima",
    "flight_finder": "Voos",
    "game_updater": "Jogos",
    "desktop_control": "Área de trabalho",
    "undo": "Desfazer",
}


def _status(result: str) -> str:
    # O que veio de fora (um e-mail, uma página) não diz se a ação deu certo.
    text = str(result or "").split("<<<UNTRUSTED", 1)[0].strip()
    head = text[:160].lower()
    if "[confirmation_pending]" in text.lower() or "status=ask" in head:
        return WAIT
    if head.startswith("status="):
        word = head[7:].split(" ", 1)[0]
        return {"failed": FAIL, "unverified": UNSURE}.get(word, OK)
    # As ferramentas mais antigas respondem em prosa.
    if re.search(r"\b(failed|error|not found|could not|couldn't|cannot|unable to|"
                 r"unknown (?:tool|action)|not available|not installed|\[not done\])", head):
        return FAIL
    return OK


def _describe(args: dict) -> str:
    """Os parâmetros em uma linha, sem segredos e sem textos longos."""
    from memory.memory_manager import looks_secret

    parts = []
    for key, value in (args or {}).items():
        if value in (None, "", [], {}):
            continue
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        text = " ".join(text.split())
        if looks_secret(key, text):
            text = "•••"
        parts.append(text if len(text) <= 90 else text[:87] + "…")
    return " · ".join(parts)[:240]


def _load() -> list[dict]:
    global _entries
    if _entries is None:
        _entries = []
        try:
            for line in PATH.read_text(encoding="utf-8").splitlines():
                try:
                    entry = json.loads(line)
                    if isinstance(entry, dict) and "at" in entry:
                        _entries.append(entry)
                except ValueError:
                    continue  # a última linha pode ter ficado pela metade
        except OSError:
            pass
        if len(_entries) > _KEEP:
            _entries = _entries[-_KEEP:]
            _rewrite()
    return _entries


def _rewrite() -> None:
    try:
        tmp = PATH.with_name(PATH.name + ".tmp")
        tmp.write_text(
            "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in _entries or []),
            encoding="utf-8",
        )
        os.replace(tmp, PATH)
    except OSError:
        pass


def record(tool: str, args: dict, result: str, seconds: float = 0.0, via: str = "") -> None:
    """Registra uma ação que acabou de responder."""
    if tool in _QUIET:
        return
    try:
        note(_LABELS.get(tool, tool.replace("_", " ").capitalize()),
             _status(result), _describe(args), seconds=seconds, via=via)
    except Exception as e:
        print(f"[History] {e}")


def note(what: str, status: str, detail: str = "", seconds: float = 0.0, via: str = "") -> None:
    """Registra algo que não é uma ferramenta, como uma confirmação respondida."""
    entry = {"at": round(time.time(), 1), "what": what, "status": status, "detail": detail}
    if seconds >= 1:
        entry["seconds"] = round(seconds, 1)
    if via:
        entry["via"] = via
    try:
        with _lock:
            entries = _load()
            entries.append(entry)
            if len(entries) > _KEEP * 2:
                del entries[:-_KEEP]
                _rewrite()
                return
            PATH.parent.mkdir(parents=True, exist_ok=True)
            with open(PATH, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception as e:
        print(f"[History] {e}")


def entries(limit: int = 200) -> list[dict]:
    """As mais recentes primeiro."""
    with _lock:
        return list(reversed(_load()[-limit:]))


def clear() -> None:
    global _entries
    with _lock:
        _entries = []
        try:
            PATH.unlink(missing_ok=True)
        except OSError as e:
            print(f"[History] could not clear: {e}")
