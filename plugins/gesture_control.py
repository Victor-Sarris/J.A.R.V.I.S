"""
gesture_control.py — controlar o computador com as mãos, pela webcam.

"ativa o controle por gestos", "quero treinar os gestos", "quais são os gestos?",
"desliga os gestos"

Este arquivo é só a porta. O trabalho está em:
    core/gestures.py ........ ligar, desligar, instalar, emprestar a câmera
    core/gesture_worker.py .. outro processo: câmera, rastreador e mouse
    core/gesture_brain.py ... o que cada sinal quer dizer
    core/gesture_hud.py ..... a mira e a mão na tela

Vem desligado, e desligado não gasta nada.
"""

from __future__ import annotations

from core import gestures
from core.outcome import done, failed

GESTURES = (
    ("Palma aberta, parada", "assume o controle"),
    ("Mover a mão", "move o cursor"),
    ("Polegar + indicador", "clica (duas vezes: duplo clique)"),
    ("Segurar a pinça e mover", "arrasta"),
    ("Polegar + médio", "botão direito"),
    ("Dois dedos, subir ou descer", "rola a página"),
    ("Duas palmas, afastar ou juntar", "zoom"),
    ("Três dedos para cima", "mostra as janelas abertas"),
    ("Três dedos para baixo", "mostra a área de trabalho"),
    ("Três dedos para o lado", "volta à janela anterior"),
    ("Hang loose, subir ou descer", "volume"),
    ("Joinha", "toca ou pausa"),
    ("Chifrinho, segurando", "roda a rotina que você escolher"),
    ("Punho fechado", "solta o controle"),
)

PLUGIN = {
    "name": "gesture_control",
    "description": (
        "Controle do computador pelos gestos da mão, vistos pela webcam: move o "
        "cursor, clica, arrasta, rola, dá zoom e muda o volume. Use quando o usuário "
        "pedir para ligar ou desligar os gestos, treinar, ou perguntar quais são. "
        "'start' liga; 'practice' liga sem mexer no mouse, para treinar; 'stop' "
        "desliga; 'status' diz como está; 'guide' abre a lista na tela. NÃO é para "
        "clicar em algo pelo usuário (use computer_use) nem para olhar pela câmera "
        "(use screen_process)."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "enum": ["start", "practice", "stop", "status", "guide"],
                "description": "start (padrão), practice, stop, status ou guide.",
            },
        },
        "required": [],
    },
    "behavior": "NON_BLOCKING",
    "scheduling": "WHEN_IDLE",
    "tier": "extra",
    "brief": "Controla o PC com gestos da mão.",
}


def run(parameters: dict, player=None, session_memory=None) -> str:
    action = str(parameters.get("action") or "start").strip().lower()
    if action in ("start", "practice"):
        return gestures.begin(action == "practice", player)
    if action == "stop":
        return done("gesture_control", running=False, was_running=gestures.stop())
    if action == "status":
        now = gestures.state()
        return done("gesture_control", running=now["running"], starting=now["starting"] or None,
                    practice=now["practice"] or None,
                    hand_in_control=now["on"] if now["running"] else None,
                    installed=gestures.ready_to_use(), last_problem=now["error"] or None)
    if action == "guide":
        gestures.guide()
        return done("gesture_control", shown_on_screen=True,
                    gestures="; ".join(f"{sign} = {what}" for sign, what in GESTURES))
    return failed("gesture_control", "ação desconhecida: use start, practice, stop, status ou guide")


def _apply(values: dict) -> tuple[bool, str]:
    """O botão das configurações: vale na hora se os gestos estiverem ligados."""
    if not gestures.running():
        return True, "Salvo. Vale da próxima vez que você ligar os gestos."
    practice = gestures.state()["practice"]
    gestures.stop()
    ok, why = gestures.start(practice)
    return (True, "Aplicado.") if ok else (False, why)


PLUGIN_SETTINGS = {
    "namespace": gestures.NS,
    "title": "GESTOS",
    "fields": [
        {"key": "sensitivity", "label": "Sensibilidade (alta = menos movimento)",
         "type": "choice", "options": ["baixa", "média", "alta"], "default": "média"},
        {"key": "hand", "label": "Mão que controla", "type": "choice",
         "options": ["qualquer", "direita", "esquerda"], "default": "qualquer"},
        {"key": "routine", "label": "Rotina do chifrinho (vazio = nenhuma)", "type": "text",
         "placeholder": "modo trabalho"},
        {"key": "panel", "label": "Mostrar a mão num canto da tela", "type": "toggle",
         "default": True},
        {"key": "all_screens", "label": "Alcançar todos os monitores", "type": "toggle",
         "default": False},
        {"key": "camera", "label": "Número da webcam (vazio = automático)", "type": "text",
         "placeholder": "0"},
    ],
    "action": {"label": "APLICAR", "run": _apply},
}
