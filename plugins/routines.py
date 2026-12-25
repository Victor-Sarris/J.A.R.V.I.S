"""
routines.py — várias ações com uma frase.

"modo trabalho" → abaixa o volume, liga o foco, abre o que você mandou.
"boa noite"     → baixa o som e bloqueia o PC.

COMO SE CRIA
    Falando: "cria a rotina academia: abre o Spotify e põe o volume em 60". O
    modelo monta os passos; aqui eles são conferidos contra as ferramentas
    instaladas ANTES de salvar, para o erro aparecer na criação e não às 7 da
    manhã. Ficam em config/routines.json, que dá para editar à mão.

O QUE UMA ROTINA NÃO PULA
    Cada passo passa pelo caminho normal da ferramenta. Desligar o PC dentro de
    uma rotina continua pedindo o botão.
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
import unicodedata
from pathlib import Path

from core import history, toolbox
from core.outcome import ask, done, failed, untrusted, unverified, unwrap

if getattr(sys, "frozen", False):
    _BASE = Path(sys.executable).parent
else:
    _BASE = Path(__file__).resolve().parent.parent

_PATH = _BASE / "config" / "routines.json"
_MAX_STEPS = 20
_lock = threading.Lock()

# Sem nomes de apps: quais são os seus, só você sabe. "Coloca o VS Code no modo
# trabalho" completa.
_DEFAULTS = {
    "modo trabalho": [
        {"tool": "computer_settings", "args": {"action": "volume_set", "value": "30"}},
        {"tool": "focus_mode", "args": {"minutes": 50, "lower_volume": False}},
    ],
    "boa noite": [
        {"tool": "computer_settings", "args": {"action": "volume_set", "value": "15"}},
        {"tool": "computer_settings", "args": {"action": "lock_screen"}},
    ],
}


def _load() -> dict[str, list[dict]]:
    try:
        data = json.loads(_PATH.read_text(encoding="utf-8"))
        return {str(k): v for k, v in data.items() if isinstance(v, list)}
    except FileNotFoundError:
        return json.loads(json.dumps(_DEFAULTS))
    except (OSError, ValueError, AttributeError) as e:
        # Não devolver as de fábrica: o próximo "salvar" gravaria por cima das suas.
        raise RuntimeError(f"config/routines.json está ilegível ({type(e).__name__})")


def _save(routines: dict) -> None:
    _PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = _PATH.with_name(_PATH.name + ".tmp")
    tmp.write_text(json.dumps(routines, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, _PATH)


def _names() -> str:
    try:
        return ", ".join(f"'{n}'" for n in _load())
    except RuntimeError:
        return "nenhuma legível"


PLUGIN = {
    "name": "routines",
    "description": (
        "Executa, cria e edita rotinas: várias ações com uma frase só. Se o que o "
        "usuário disser for o nome de uma rotina, chame action='run' com ela em "
        f"vez de fazer os passos um a um. Rotinas que existem: {_names()}. Para "
        "criar ou mudar ('cria a rotina X', 'coloca o Spotify no modo trabalho') "
        "use action='save' com a lista COMPLETA de passos; ao mudar uma, veja "
        "antes os passos atuais com action='show'."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "enum": ["run", "list", "show", "save", "delete"],
                "description": "run, list, show, save ou delete.",
            },
            "name": {
                "type": "STRING",
                "description": "Nome da rotina, no idioma do usuário.",
            },
            "steps": {
                "type": "STRING",
                "description": (
                    "Só em save: lista JSON, na ordem. Cada passo é "
                    '{"tool": nome de uma ferramenta sua, "args": os parâmetros dela}. '
                    'Ex: [{"tool":"open_app","args":{"app_name":"Spotify"}},'
                    '{"tool":"wait","args":{"seconds":3}},'
                    '{"tool":"computer_settings","args":{"action":"volume_set","value":"40"}}]'
                ),
            },
        },
        "required": ["action"],
    },
    "behavior": "NON_BLOCKING",
    "scheduling": "WHEN_IDLE",
    "tier": "extra",
    "brief": "Executa ou cria uma rotina com várias ações.",
}


def _fold(text: str) -> str:
    text = unicodedata.normalize("NFKD", str(text))
    text = "".join(c for c in text if not unicodedata.combining(c)).lower()
    return " ".join(re.findall(r"[a-z0-9]+", text))


def _find(routines: dict, name: str) -> list[str]:
    wanted = _fold(name)
    if not wanted:
        return []
    exact = [n for n in routines if _fold(n) == wanted]
    if exact:
        return exact
    words = set(wanted.split()) - {"rotina", "a", "o", "do", "da", "modo", "ativa", "liga"}
    return [n for n in routines if words and words <= set(_fold(n).split())]


def _check(steps) -> tuple[list[dict], str]:
    """(passos limpos, "") ou ([], o que está errado)."""
    if isinstance(steps, str):
        try:
            steps = json.loads(steps)
        except ValueError:
            return [], "os passos não são uma lista JSON válida"
    if not isinstance(steps, list) or not steps:
        return [], "a rotina precisa de pelo menos um passo"
    if len(steps) > _MAX_STEPS:
        return [], f"são no máximo {_MAX_STEPS} passos"
    known = toolbox.tools()
    clean = []
    for i, step in enumerate(steps, 1):
        if not isinstance(step, dict):
            return [], f"o passo {i} não tem o formato certo"
        tool, args = str(step.get("tool") or ""), step.get("args") or {}
        if not isinstance(args, dict):
            return [], f"os parâmetros do passo {i} precisam ser um objeto"
        if tool == "wait":
            clean.append({"tool": tool, "args": args})
            continue
        if tool == "routines":
            return [], "uma rotina não pode chamar outra"
        if tool not in known:
            return [], f"não existe a ferramenta '{tool}' (passo {i})"
        schema = known[tool]
        missing = [k for k in schema.get("required") or [] if k not in args]
        if missing:
            return [], f"no passo {i}, '{tool}' precisa de: {', '.join(missing)}"
        odd = [k for k in args if k not in (schema.get("properties") or {})]
        if odd:
            return [], f"no passo {i}, '{tool}' não tem o parâmetro: {', '.join(odd)}"
        clean.append({"tool": tool, "args": args})
    return clean, ""


def _line(step: dict) -> str:
    args = ", ".join(f"{k}={v}" for k, v in (step.get("args") or {}).items())
    return f"{step['tool']}({args})"


def _run_steps(name: str, steps: list[dict], player) -> str:
    problems, waiting, brought = [], [], []
    for i, step in enumerate(steps, 1):
        tool, args = step.get("tool"), dict(step.get("args") or {})
        if tool == "wait":
            try:
                time.sleep(max(0.0, min(60.0, float(args.get("seconds", 1)))))
            except (TypeError, ValueError):
                pass
            continue
        began = time.monotonic()
        try:
            result = str(toolbox.run(tool, args) if tool != "routines" else "status=failed")
        except Exception as e:
            result = f"status=failed reason={type(e).__name__}"
        history.record(tool, args, result, time.monotonic() - began, via=name)
        status = history._status(result)
        if "<<<UNTRUSTED" in result:
            # Um passo que lê ("lê meus e-mails") traz algo para ser contado.
            brought.append(untrusted(tool, unwrap(result)[:3000]))
        if status == history.WAIT:
            waiting.append(_line(step))
        elif status != history.OK:
            problems.append(f"{_line(step)}: {result[:160]}")
    facts = {
        "routine": name,
        "steps": len(steps),
        "waiting_for_the_user": "; ".join(waiting) or None,
    }
    if problems:
        return unverified("routines", f"{len(problems)} passo(s) com problema: "
                          + " | ".join(problems), **facts) + _with(brought)
    result = done("routines", **facts)
    if waiting:
        result += (" -- [CONFIRMATION_PENDING] Some steps wait for the button on the "
                   "user's screen or phone. Say so in one short sentence.")
    return result + _with(brought)


def _with(brought: list[str]) -> str:
    return "\n" + "\n".join(brought) if brought else ""


def run(parameters: dict, player=None, session_memory=None) -> str:
    action = str(parameters.get("action") or "list").strip().lower()
    name = " ".join(str(parameters.get("name") or "").split())
    try:
        with _lock:
            routines = _load()
            if action == "save":
                if not name:
                    return ask("routines", "qual o nome da rotina?")
                steps, why = _check(parameters.get("steps"))
                if why:
                    return failed("routines", why, tools=", ".join(sorted(toolbox.tools())))
                same = [n for n in routines if _fold(n) == _fold(name)]
                name = same[0] if same else name[:60]
                routines[name] = steps
                _save(routines)
                return done("routines", saved=name, steps="; ".join(map(_line, steps)))
            found = _find(routines, name)
            if action == "delete" and len(found) == 1:
                gone = routines.pop(found[0])
                _save(routines)
                return done("routines", deleted=found[0], steps="; ".join(map(_line, gone)))
    except (RuntimeError, OSError) as e:
        return failed("routines", str(e))

    if action == "list":
        return done("routines", routines="; ".join(
            f"{n} ({len(s)} passos)" for n, s in routines.items()) or "nenhuma")
    if len(found) > 1:
        return ask("routines", "qual delas?", options=", ".join(found))
    if not found:
        return failed("routines", "não existe essa rotina", wanted=name,
                      routines=", ".join(routines) or "nenhuma")
    if action == "show":
        return done("routines", routine=found[0],
                    steps=json.dumps(routines[found[0]], ensure_ascii=False))
    return _run_steps(found[0], routines[found[0]], player)
