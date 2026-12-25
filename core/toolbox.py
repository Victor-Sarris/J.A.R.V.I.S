"""
core/toolbox.py — chamar uma ferramenta pelo nome, de dentro de outra.

As rotinas (plugins/routines.py) executam open_app, computer_settings e o que mais
estiver instalado. Os registros vivem em main.py; isto é só a porta, ligada uma vez
na inicialização. Uma ferramenta chamada por aqui passa pelo mesmo caminho de
sempre: quem pede confirmação continua pedindo.
"""

from __future__ import annotations

from typing import Callable

_run: Callable[[str, dict], str] | None = None
_declarations: Callable[[], list[dict]] | None = None


def bind(run: Callable[[str, dict], str], declarations: Callable[[], list[dict]]) -> None:
    global _run, _declarations
    _run, _declarations = run, declarations


def tools() -> dict[str, dict]:
    """nome → parâmetros declarados, só do que está ligado agora."""
    if _declarations is None:
        return {}
    return {d["name"]: d.get("parameters") or {} for d in _declarations()}


def run(name: str, args: dict) -> str:
    if _run is None:
        return f"Tool '{name}' failed: the assistant is still starting."
    return _run(name, args)
