"""
phone.py — o celular conectado ao painel.

"manda uma notificação pro meu celular", "quanto tem de bateria no celular?",
"desconecta os celulares".

Substitui o jarvis_bridge.py, que abria um segundo servidor, com pareamento
próprio, para fazer isto. A conexão agora é uma só, a do painel
(dashboard/server.py), e quem pareia é o botão Acesso Remoto do HUD.
"""

from __future__ import annotations

from core.outcome import done, failed, unverified

PLUGIN = {
    "name": "phone",
    "description": (
        "Fala com o celular do usuário. action='notify' envia uma notificação "
        "('me avisa no celular', 'manda pro meu celular'); 'status' diz quais "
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
                "enum": ["notify", "status", "disconnect"],
                "description": "notify, status ou disconnect.",
            },
            "message": {
                "type": "STRING",
                "description": (
                    "Texto da notificação, no idioma do usuário (action='notify')."
                ),
            },
        },
        "required": ["action"],
    },
    "tier": "extra",
    "brief": "Notifica o celular do usuário e diz a bateria dele.",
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


def run(parameters: dict, player=None, session_memory=None) -> str:
    from dashboard.server import active

    dashboard = active()
    if dashboard is None:
        return failed("phone", "o painel do celular não está rodando")

    action = str(parameters.get("action") or "").strip().lower()
    if action == "notify":
        return _notify(dashboard, str(parameters.get("message") or "").strip())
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
    return failed("phone", "ação desconhecida: use notify, status ou disconnect")
