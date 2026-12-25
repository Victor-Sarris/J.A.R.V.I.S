"""
focus_mode.py — Pomodoro com consequências.

"Jarvis, modo foco por 25 minutos" → fecha os apps que vão te interromper,
abaixa o volume, inicia um timer, e avisa quando acaba.
"quanto falta?", "mais 10 minutos", "cancela o foco", "4 pomodoros".

O QUE ESTE PLUGIN COMBINA
    Fechar apps E iniciar timer E avisar no fim, numa única frase do
    usuário. É o que só um assistente com "corpo" consegue fazer — um
    timer de celular não fecha o Slack.

POR QUE NÃO RESTAURAR OS APPS NO FIM
    Fechar Slack/Discord por 25 min e reabrir automaticamente é o oposto
    de foco — o usuário vê uma avalanche de notificações acumuladas de
    uma vez. Se ele quer os apps de volta, ele fala "abre o Slack". A
    ausência é o feature.

SÓ PELO NOME DO PROGRAMA, NUNCA PELO TÍTULO DA JANELA
    appidentity também acha um app pelo título, o que serve para "traz a
    janela do relatório". Aqui fecharia o navegador inteiro porque uma aba se
    chama "WhatsApp", ou o editor porque o arquivo é "signal.py".

E SE O APP TIVER ALGO NÃO SALVO
    request_close() do appidentity pede para fechar (WM_CLOSE), nunca mata.
    Se o app mostrar um "salvar antes de fechar?", ele fica aberto e a
    resposta diz qual foi, para o usuário decidir.

O VOLUME
    "desfaz" devolve o volume de antes, e cancelar o foco também — a não
    ser que alguém tenha mexido nele no meio do caminho.

UM FOCO POR VEZ
    Pedir outro com um em andamento troca o antigo pelo novo. Antes os dois
    timers corriam, e o primeiro avisava no meio do segundo.
"""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor

from core.outcome import done, failed, started, unverified

_DEFAULT_DISTRACTORS = (
    "slack",
    "discord",
    "telegram",
    "whatsapp",
    "teams",
    "skype",
    "signal",
)

_FOCUS_VOLUME = 30  # % — música baixa o suficiente pra não tirar do estado
_MAX_MINUTES = 180

PLUGIN = {
    "name": "focus_mode",
    "description": (
        "Inicia um período de foco: fecha os apps que costumam interromper "
        "(Slack, Discord, Telegram, WhatsApp, Teams), abaixa o volume, e "
        "avisa quando o tempo acabar. Use quando o usuário disser 'modo "
        "foco', 'me deixa focado por X minutos', 'pomodoro', 'vou trabalhar "
        "sem interrupção'. Com um foco em andamento: action='status' para "
        "'quanto falta?', 'extend' para 'mais 10 minutos', 'stop' para "
        "'cancela o foco'. NÃO use para um lembrete comum (use reminder) nem "
        "para fechar UM app específico."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "enum": ["start", "status", "extend", "stop"],
                "description": "start (padrão), status, extend ou stop.",
            },
            "minutes": {
                "type": "INTEGER",
                "description": (
                    "Duração em minutos (padrão 25 — pomodoro clássico). Em "
                    "extend, quantos minutos somar (padrão 10)."
                ),
            },
            "cycles": {
                "type": "INTEGER",
                "description": "Quantos períodos seguidos, com pausa entre eles (padrão 1).",
            },
            "break_minutes": {
                "type": "INTEGER",
                "description": "Pausa entre os períodos (padrão 5). Só com cycles.",
            },
            "apps_to_close": {
                "type": "ARRAY",
                "items": {"type": "STRING"},
                "description": (
                    "Nomes de apps a fechar. Se omitido, usa: "
                    "slack, discord, telegram, whatsapp, teams, skype, signal."
                ),
            },
            "lower_volume": {
                "type": "BOOLEAN",
                "description": "Se verdadeiro (padrão), abaixa o volume para 30%.",
            },
        },
        "required": [],
    },
    "behavior": "NON_BLOCKING",
    # Era SILENT: "o Discord não fechou, está perguntando se salva" nunca era dito.
    "scheduling": "WHEN_IDLE",
    "tier": "extra",
}


class _Session:
    """Um foco em andamento. As horas são do relógio de parede: se o PC dormir no
    meio, o tempo continua contando, como em qualquer timer."""

    def __init__(self, minutes: float, cycles: int, pause: float, old_volume: int | None):
        self.minutes, self.cycles, self.pause = minutes, cycles, pause
        self.old_volume = old_volume
        self.cycle = 1
        self.resting = False
        self.until = time.time() + minutes * 60
        self.cancelled = threading.Event()

    def wait(self) -> bool:
        """Até a hora marcada, que pode mudar no caminho. False se cancelaram."""
        while (left := self.until - time.time()) > 0:
            if self.cancelled.wait(min(left, 5.0)):
                return False
        return not self.cancelled.is_set()

    def left(self) -> str:
        seconds = max(0, self.until - time.time())
        return "menos de 1 minuto" if seconds < 60 else _human_minutes(round(seconds / 60))


_lock = threading.Lock()
_current: _Session | None = None


def _human_minutes(m: float) -> str:
    return "1 minuto" if round(m) == 1 else f"{round(m)} minutos"


def _close_distractors(apps: list[str], player=None) -> tuple[int, list[str]]:
    """Fecha cada app da lista. Retorna (quantos_fechou, falhas)."""
    try:
        from core import appidentity
    except Exception as e:
        return 0, [f"appidentity indisponível: {e}"]

    def _close(target) -> tuple[bool, str]:
        try:
            gone, reason = appidentity.request_close(target, timeout=3.0)
        except Exception as e:
            return False, f"{target.label}: {e}"
        if gone and player:
            try:
                player.write_log(f"JARVIS: fechei {target.label}")
            except Exception:
                pass
        return gone, "" if gone or not reason else f"{target.label}: {reason}"

    def _is(name: str, process: str) -> bool:
        stem = appidentity.fold(process.rsplit(".", 1)[0])
        return len(stem) >= 4 and any(
            appidentity._score(q, process, []) for q in appidentity.spelling_variants(name))

    targets: dict[int, object] = {}
    failures: list[str] = []
    try:
        import psutil

        # Uma olhada barata nos nomes. running() lê processo por processo e as
        # janelas de todos: fazer isso sete vezes para achar dois apps custava
        # segundos.
        names = {p.info["name"] for p in psutil.process_iter(["name"]) if p.info["name"]}
    except Exception as e:
        return 0, [f"lista de programas indisponível: {e}"]
    for name in apps:
        try:
            if not any(_is(name, process) for process in names):
                continue
            # Só o melhor resultado — evita variantes (DiscordCanary, etc.) a
            # menos que o usuário tenha pedido o nome completo.
            matches = [m for m in appidentity.running(name, include_self=False)
                       if _is(name, m.name)]
            for match in matches[:1]:
                targets[match.pid] = match
        except Exception as e:
            failures.append(f"{name}: {e}")
    if not targets:
        return 0, failures
    # Todos de uma vez: cada um pode levar 3 s para responder, e eram em fila.
    with ThreadPoolExecutor(max_workers=len(targets)) as pool:
        results = list(pool.map(_close, targets.values()))
    failures += [why for _, why in results if why]
    return sum(gone for gone, _ in results), failures


def _lower_volume_with_undo() -> int | None:
    """Abaixa volume e registra undo. O volume de antes, ou None se não mudou."""
    try:
        from actions.computer_settings import volume_get, volume_set
        from core.undo import push_undo

        old = volume_get()
        if old is None or old <= _FOCUS_VOLUME:
            return None  # já está baixo; "abaixar" para 30 aumentaria
        volume_set(_FOCUS_VOLUME)
        push_undo(
            f"volume de volta pra {old}%",
            lambda ov=old: volume_set(ov) or "ok",
        )
        return old
    except Exception as e:
        print(f"[focus_mode] volume: {e}")
        return None


def _volume_back(session: _Session) -> bool:
    if session.old_volume is None:
        return False
    try:
        from actions.computer_settings import volume_get, volume_set

        if abs((volume_get() or 0) - _FOCUS_VOLUME) > 1:
            return False  # alguém já mudou: é o volume que a pessoa quer
        volume_set(session.old_volume)
        return True
    except Exception:
        return False


def _announce(player, text: str) -> None:
    print(f"[focus_mode] {text}")
    try:
        from core import sfx

        sfx.play("ask")  # chega mesmo se a conversa estiver desconectada
    except Exception:
        pass
    try:
        if player:
            player.write_log(f"JARVIS: {text}")
            if hasattr(player, "request_say"):
                player.request_say(
                    f"[MODO FOCO] {text} Avise o usuário em uma frase curta, no idioma dele.")
    except Exception:
        pass


def _run_session(session: _Session, player) -> None:
    global _current
    total = _human_minutes(session.minutes)
    while session.wait():
        with _lock:
            if session.cancelled.is_set():
                return
            if session.until > time.time():
                continue  # ganhou mais tempo bem na hora
            last = session.cycle >= session.cycles and not session.resting
            if last:
                _current = None
            elif session.resting:
                session.resting = False
                session.cycle += 1
                session.until = time.time() + session.minutes * 60
            else:
                session.resting = True
                session.until = time.time() + session.pause * 60
        if session.resting:
            _announce(player, f"Período {session.cycle} de {session.cycles} concluído. "
                              f"Pausa de {_human_minutes(session.pause)}.")
        elif not last:
            _announce(player, f"Pausa encerrada. Começou o período {session.cycle} de "
                              f"{session.cycles}, de {total}.")
        else:
            _announce(player, f"Foco encerrado. Foram {total}." if session.cycles == 1 else
                      f"Foco encerrado. Foram {session.cycles} períodos de {total}.")
            return


def _number(value, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _manage(action: str, parameters: dict) -> str:
    global _current
    with _lock:
        session = _current
        if session is None:
            return failed("focus_mode", "não há nenhum foco em andamento")
        if action == "stop":
            session.cancelled.set()
            _current = None
        elif action == "extend":
            extra = _number(parameters.get("minutes"), 10)
            if not 0 < extra <= _MAX_MINUTES:
                return failed("focus_mode", f"dá para somar de 1 a {_MAX_MINUTES} minutos")
            session.until += extra * 60
    if action == "stop":
        return done("focus_mode", stopped=True, time_left=session.left(),
                    volume_restored=_volume_back(session))
    return done(
        "focus_mode",
        now="pausa" if session.resting else "foco",
        time_left=session.left(),
        period=f"{session.cycle} de {session.cycles}" if session.cycles > 1 else None,
    )


def run(parameters: dict, player=None, session_memory=None) -> str:
    global _current

    action = str(parameters.get("action") or "start").strip().lower()
    if action in ("status", "extend", "stop"):
        return _manage(action, parameters)

    minutes = _number(parameters.get("minutes"), 25.0)
    if minutes <= 0:
        return failed("focus_mode", "duração precisa ser positiva.")
    if minutes > _MAX_MINUTES:
        return failed("focus_mode", "acima de 3 horas — use um lembrete (reminder) pra isso.")
    cycles = int(max(1, min(8, _number(parameters.get("cycles"), 1))))
    pause = max(1.0, min(60.0, _number(parameters.get("break_minutes"), 5)))

    apps = parameters.get("apps_to_close")
    if not isinstance(apps, list) or not apps:
        apps = list(_DEFAULT_DISTRACTORS)
    apps = [str(a).strip() for a in apps if str(a).strip()]

    # 1. Fecha apps
    closed, failures = _close_distractors(apps, player)

    # 2. Abaixa volume (com undo)
    lower = parameters.get("lower_volume", True)
    old_volume = _lower_volume_with_undo() if lower else None

    # 3. Timer, no lugar do que estiver correndo
    session = _Session(minutes, cycles, pause, old_volume)
    with _lock:
        previous, _current = _current, session
        if previous is not None:
            previous.cancelled.set()
            if session.old_volume is None:
                session.old_volume = previous.old_volume
    threading.Thread(target=_run_session, args=(session, player), daemon=True,
                     name=f"focus-{int(minutes * 60)}s").start()

    tempo = _human_minutes(minutes)
    facts = {
        "duration": tempo,
        "cycles": cycles if cycles > 1 else None,
        "break": _human_minutes(pause) if cycles > 1 else None,
        "apps_closed": closed,
        "volume_set": old_volume is not None,
        "replaced_previous": True if previous is not None else None,
    }
    if failures:
        return unverified(
            "focus_mode",
            f"timer de {tempo} iniciado, mas {len(failures)} app(s) não fecharam",
            failures=", ".join(failures[:3]),
            **facts,
        )

    return started(
        "focus_mode",
        **facts,
        note="o aviso chega sozinho quando o tempo acabar",
    )
