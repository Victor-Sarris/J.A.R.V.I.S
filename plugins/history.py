"""
history.py — "o que você fez hoje?"

Lê o registro de core/history.py. O painel com a lista completa fica em
🎛 → HISTÓRICO DE AÇÕES.
"""

from __future__ import annotations

from datetime import datetime

from core import history
from core.outcome import done, untrusted

PLUGIN = {
    "name": "action_history",
    "description": (
        "Lista o que você (JARVIS) já fez neste computador: ações, horário e se "
        "deram certo. Use para 'o que você fez hoje?', 'você abriu o Spotify?', "
        "'deu certo aquilo?', 'o que falhou?'. NÃO é a memória sobre o usuário "
        "(use recall_memory) nem serve para desfazer (use undo)."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "today": {
                "type": "BOOLEAN",
                "description": "Só hoje. Padrão: verdadeiro.",
            },
            "only_problems": {
                "type": "BOOLEAN",
                "description": "Só o que falhou ou não pôde ser confirmado.",
            },
        },
        "required": [],
    },
    "tier": "extra",
    "brief": "Diz o que o JARVIS já fez e se deu certo.",
}

_WORDS = {
    history.OK: "feito",
    history.WAIT: "esperando resposta",
    history.UNSURE: "não confirmado",
    history.FAIL: "falhou",
}


def run(parameters: dict, player=None, session_memory=None) -> str:
    rows = history.entries(200)
    if parameters.get("today", True) is not False:
        day = datetime.now().date()
        rows = [r for r in rows if datetime.fromtimestamp(r["at"]).date() == day]
    if parameters.get("only_problems") is True:
        rows = [r for r in rows if r["status"] in (history.FAIL, history.UNSURE)]
    if not rows:
        return done("action_history", entries=0)
    lines = [
        f"{datetime.fromtimestamp(r['at']):%d/%m %H:%M} {r['what']}: "
        f"{_WORDS.get(r['status'], r['status'])}"
        + (f" ({r['detail']})" if r.get("detail") else "")
        for r in rows[:40]
    ]
    more = f"\n(+{len(rows) - 40} mais antigas)" if len(rows) > 40 else ""
    # Os detalhes trazem nomes de arquivo, buscas e mensagens: texto de fora.
    return untrusted("history", "Mais recentes primeiro:\n" + "\n".join(lines) + more)
