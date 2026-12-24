"""
computer_use.py — controle do desktop guiado por visão.

Um agente curto: tira screenshot → o modelo escolhe UM passo → executa →
repete, até cumprir o objetivo ou estourar o limite.

POR QUE É UM LOOP E NÃO UMA AÇÃO
    "Abre o navegador e pesquisa X" não é uma chamada pyautogui — é uma
    sequência que depende do que apareceu na tela entre cada passo. O modelo
    precisa VER o resultado do clique anterior para decidir o próximo.

POR QUE VERBOS FIXOS
    Aceitar código ou strings de shell seria execução arbitrária exposta ao
    LLM, que lê web. Injeção de prompt viraria RCE. Aqui o modelo escolhe
    entre verbos nomeados; o pior que consegue é o pior clique possível,
    não o pior comando possível.

O RISCO, SEM ENFEITE
    Controle de mouse+teclado + LLM que lê web = injeção vira ação.
    Mitigações que cabem neste arquivo:
      - verbos fixos (sem código, sem shell)
      - ação destrutiva → botão CONFIRMAR no HUD (core/confirm.py). O modelo
        não tem como apertar esse botão; um "sim" falado também não vale
      - detecção de loop em mesmo pixel → ask
      - verificação independente do `done`; sem verificação, sai `unverified`
      - mouse no canto superior esquerdo aborta a tarefa inteira
      - limite de passos e timeout (checado a cada passo)
      - toda ação vai pro log e o modelo vê o histórico
    O que NÃO cabe aqui: sandbox de verdade. Se você tem dados sensíveis
    nessa máquina, considere rodar isso numa sessão/conta separada, ou
    mantenha o JARVIS supervisionado.
"""

from __future__ import annotations

import ctypes
import io
import re
import sys
import time

from core import confirm, gemini
from core.lazyimport import LazyModule, installed
from core.outcome import ask, done, failed, unverified

_PYAUTOGUI = installed("pyautogui")
pyautogui = LazyModule(
    "pyautogui",
    lambda m: (setattr(m, "FAILSAFE", True), setattr(m, "PAUSE", 0.05)),
)
# Failsafe: jogar o mouse no canto superior esquerdo aborta o pyautogui.
# É o botão de pânico que o usuário tem. Não remova.

MAX_STEPS_DEFAULT = 15
MAX_STEPS_HARD = 30
TIMEOUT_S = 120.0
WAIT_SECONDS_MAX = 8.0

# Padrões que, se aparecerem num `type` ou `key`, escalam para o humano.
# A ideia não é censurar — é dar ao humano a chance de ver antes de um
# `rm -rf /` digitado por acidente.
_CATASTROPHIC_PATTERNS = (
    r"rm\s+-[a-z]*r[a-z]*f[a-z]*\s+/",  # rm -rf /  e variantes
    r"rm\s+-[a-z]*r[a-z]*f[a-z]*\s+~",
    r"mkfs\.[a-z0-9]+",
    r"dd\s+if=.*of=/dev/",
    r"format\s+[a-z]:",
    r"del\s+/[fsq].*[a-z]:\\",
    r":\(\)\s*\{.*\};:",  # fork bomb
    r"diskpart",
)
_KEY_LIKE = (
    r"sk-[A-Za-z0-9]{20,}",  # OpenAI
    r"AIza[A-Za-z0-9_\-]{30,}",  # Google
    r"ghp_[A-Za-z0-9]{30,}",  # GitHub
    r"xoxb-[0-9A-Za-z\-]{20,}",  # Slack
)
_CATASTROPHIC_RE = re.compile("|".join(_CATASTROPHIC_PATTERNS), re.IGNORECASE)
_KEY_RE = re.compile("|".join(_KEY_LIKE))


PLUGIN = {
    "name": "computer_use",
    "description": (
        "Executa um objetivo no desktop controlando mouse e teclado, guiado "
        "por captura de tela. Use para tarefas que exigem vários passos em "
        "apps sem API: 'abre o navegador e pesquisa X', 'preenche o "
        "formulário com os dados do arquivo Y', 'navega até a página Z e "
        "clica no botão de download'. NÃO use para uma única ação isolada "
        "(use computer_control) nem para abrir/fechar app (use app open/close)."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "goal": {
                "type": "STRING",
                "description": "O objetivo em linguagem natural, específico e verificável.",
            },
            "max_steps": {
                "type": "INTEGER",
                "description": f"Limite de passos (padrão {MAX_STEPS_DEFAULT}, máximo {MAX_STEPS_HARD}).",
            },
        },
        "required": ["goal"],
    },
    "behavior": "NON_BLOCKING",
    "scheduling": "WHEN_IDLE",
    "tier": "extra",
}


# ─────────────────────────────────────────────────────────────────────────────
#  Coordenadas: a captura é em pixels físicos; pyautogui pode estar em lógicos
# ─────────────────────────────────────────────────────────────────────────────

# (left, top, sx, sy) da última captura. `left`/`top` são a origem da área
# capturada no desktop virtual: com um monitor à esquerda do principal, ela é
# negativa. sx/sy são pixels físicos por unidade do pyautogui.
_geometry: tuple[int, int, float, float] = (0, 0, 1.0, 1.0)


def _measure(monitors: list[dict]) -> tuple[int, int, float, float]:
    """Relação entre a imagem capturada e as coordenadas do pyautogui.

    A captura cobre TODOS os monitores e pyautogui.size() mede só o principal.
    Dividir um pelo outro só dá a escala certa com uma tela; com duas telas
    Full HD lado a lado dá 2.0 e todo clique cai na metade do caminho. A escala
    sai do monitor principal — o que está na origem — contra ele mesmo.
    """
    area = monitors[0]
    left, top = int(area["left"]), int(area["top"])
    primary = next(
        (m for m in monitors[1:] if m["left"] == 0 and m["top"] == 0),
        monitors[1] if len(monitors) > 1 else area,
    )
    try:
        lw, lh = pyautogui.size()
        sx, sy = primary["width"] / lw, primary["height"] / lh
    except Exception:
        sx = sy = 1.0
    return left, top, sx or 1.0, sy or 1.0


def _to_click_coords(x: int, y: int) -> tuple[int, int]:
    left, top, sx, sy = _geometry
    return int(round((x + left) / sx)), int(round((y + top) / sy))


# ─────────────────────────────────────────────────────────────────────────────
#  Captura e prompt
# ─────────────────────────────────────────────────────────────────────────────


def _screenshot() -> tuple[bytes, tuple[int, int]]:
    """PNG de todos os monitores + (largura, altura) em pixels físicos."""
    global _geometry
    import mss
    from PIL import Image

    with mss.mss() as sct:
        # Medido a cada captura: ligar um monitor no meio muda a conta.
        _geometry = _measure(sct.monitors)
        raw = sct.grab(sct.monitors[0])
        img = Image.frombytes("RGB", raw.size, raw.rgb)
        buf = io.BytesIO()
        img.save(buf, format="PNG", optimize=True)
        return buf.getvalue(), img.size


def _to_part(png: bytes):
    from google.genai import types as gtypes

    return gtypes.Part.from_bytes(data=png, mime_type="image/png")


def _cursor_pos() -> str:
    """Posição do cursor nas coordenadas da captura — as mesmas que o modelo usa."""
    try:
        x, y = pyautogui.position()
        left, top, sx, sy = _geometry
        return f"({int(round(x * sx)) - left}, {int(round(y * sy)) - top})"
    except Exception:
        return "desconhecida"


def _build_prompt(goal: str, history: list[dict], size: tuple[int, int]) -> str:
    w, h = size
    hist = (
        "\n".join(
            f"  {i+1}. {s['action']} {_mask(s.get('args', {}))}"
            + (f"  [motivo: {s['reason']}]" if s.get("reason") else "")
            + " → "
            + ("ok" if s["ok"] else f"FALHOU: {s['detail']}")
            for i, s in enumerate(history)
        )
        or "  (nenhum passo ainda)"
    )
    return f"""Você está controlando o mouse e o teclado de um computador.
A captura de tela tem {w}×{h} pixels FÍSICOS.
Referência de coordenadas: (0,0) = canto superior esquerdo,
({w},{h}) = canto inferior direito. Use o sistema da captura —
o plugin reescala para o sistema do SO automaticamente.

OBJETIVO: {goal}

POSIÇÃO ATUAL DO CURSOR: {_cursor_pos()}

PASSOS JÁ EXECUTADOS:
{hist}

Responda SOMENTE com JSON, uma destas formas:
  {{"action":"click","x":<int>,"y":<int>,"button":"left"|"right","reason":"..."}}
  {{"action":"move","x":<int>,"y":<int>,"reason":"..."}}
  {{"action":"type","text":"...","reason":"..."}}
  {{"action":"key","combo":"ctrl+s","reason":"..."}}
  {{"action":"scroll","direction":"up"|"down","amount":<int>,"reason":"..."}}
  {{"action":"wait","seconds":<float ≤ {WAIT_SECONDS_MAX}>,"reason":"..."}}
  {{"action":"screenshot","reason":"reavaliar sem agir"}}
  {{"action":"done","summary":"o que foi feito"}}
  {{"action":"ask","question":"o que você precisa saber"}}

REGRAS:
- UM passo por resposta. Na próxima rodada você vê o resultado.
- "wait" existe para interfaces que demoram a carregar; "screenshot"
  existe para reavaliar a tela sem agir.
- Se o próximo passo puder destruir ou tornar público algo (Apagar, Excluir,
  Formatar, Fechar sem salvar, Enviar mensagem, Confirmar compra), devolva o
  passo normalmente com "destructive": true. O usuário recebe um botão para
  confirmar na tela e o passo só acontece se ele apertar.
- NÃO digite senhas, chaves de API, ou comandos de shell destrutivos.
- "amount" do scroll é em cliques da roda do mouse (3 ≈ meia tela).
- Se estiver travado há 2 passos no mesmo ponto, use "ask".
- Não invente: se não vê o que precisa, descreva o que vê com "ask".
"""


# ─────────────────────────────────────────────────────────────────────────────
#  Filtro de segurança — pré-execução, antes do pyautogui
# ─────────────────────────────────────────────────────────────────────────────


def _is_dangerous(action: str, decision: dict) -> str | None:
    """Retorna o motivo se a ação precisa do botão; None se pode seguir."""
    if str(decision.get("destructive", "")).lower() == "true":
        return "pode apagar, enviar ou comprar algo"
    if action == "type":
        text = str(decision.get("text", ""))
        if _CATASTROPHIC_RE.search(text):
            return "comando de shell potencialmente catastrófico"
        if _KEY_RE.search(text):
            return "string com aparência de chave de API/senha"
    elif action == "key":
        combo = str(decision.get("combo", "")).lower().strip()
        # Combos que fecham o app ativo podem descartar trabalho não salvo.
        # Não é bloqueio — é escala. O usuário decide.
        if combo in ("alt+f4", "cmd+q", "super+q", "ctrl+alt+delete"):
            return f"atalho '{combo}' pode fechar app/perder dados"
    return None


def _mask(args: dict) -> dict:
    """Esconde do log e do histórico um texto com cara de chave."""
    return {
        k: "•••" if isinstance(v, str) and _KEY_RE.search(v) else v
        for k, v in args.items()
    }


# ─────────────────────────────────────────────────────────────────────────────
#  Digitação
# ─────────────────────────────────────────────────────────────────────────────
#
# pyautogui.write() só conhece ASCII e PULA o resto sem avisar: "ação" vira
# "ao" e a chamada devolve sucesso. Em teclado ABNT2, ' " ~ ^ ` são teclas
# mortas e também saem errado. Só o que é seguro vai por ali.

_PLAIN_RE = re.compile(r"[A-Za-z0-9 .,\-]+")


class _KeyInput(ctypes.Structure):
    _fields_ = [
        ("vk", ctypes.c_uint16),
        ("scan", ctypes.c_uint16),
        ("flags", ctypes.c_uint32),
        ("time", ctypes.c_uint32),
        ("extra", ctypes.c_size_t),
    ]


class _MouseInput(ctypes.Structure):  # só para o union ter o tamanho certo
    _fields_ = [
        ("dx", ctypes.c_int32),
        ("dy", ctypes.c_int32),
        ("data", ctypes.c_uint32),
        ("flags", ctypes.c_uint32),
        ("time", ctypes.c_uint32),
        ("extra", ctypes.c_size_t),
    ]


class _InputUnion(ctypes.Union):
    _fields_ = [("ki", _KeyInput), ("mi", _MouseInput)]


class _Input(ctypes.Structure):
    _fields_ = [("type", ctypes.c_uint32), ("u", _InputUnion)]


def _unicode_events(text: str) -> list[_Input]:
    """Um par aperta/solta por unidade UTF-16 (emoji usa duas)."""
    events = []
    data = text.encode("utf-16-le")
    for i in range(0, len(data), 2):
        unit = int.from_bytes(data[i : i + 2], "little")
        for flags in (0x0004, 0x0004 | 0x0002):  # UNICODE, UNICODE | KEYUP
            event = _Input(type=1)  # INPUT_KEYBOARD
            event.u.ki = _KeyInput(0, unit, flags, 0, 0)
            events.append(event)
    return events


def _type_unicode_windows(text: str) -> tuple[bool, str]:
    for start in range(0, len(text), 20):
        pyautogui.failSafeCheck()
        events = _unicode_events(text[start : start + 20])
        array = (_Input * len(events))(*events)
        sent = ctypes.windll.user32.SendInput(
            len(events), array, ctypes.sizeof(_Input)
        )
        if sent != len(events):
            return False, "o Windows bloqueou a digitação nessa janela"
        time.sleep(0.02)
    return True, ""


def _type_clipboard(text: str) -> tuple[bool, str]:
    if not installed("pyperclip"):
        return False, "digitar acentos aqui exige o pacote pyperclip"
    import pyperclip

    previous = pyperclip.paste()
    pyperclip.copy(text)
    try:
        time.sleep(0.1)
        pyautogui.hotkey("command" if sys.platform == "darwin" else "ctrl", "v")
        time.sleep(0.3)
    finally:
        pyperclip.copy(previous)
    return True, ""


def _type_text(text: str) -> tuple[bool, str]:
    lines = text.replace("\r\n", "\n").split("\n")
    for i, line in enumerate(lines):
        if i:
            pyautogui.press("enter")
        if not line:
            continue
        if _PLAIN_RE.fullmatch(line):
            pyautogui.write(line, interval=0.02)
            continue
        if sys.platform == "win32":
            ok, why = _type_unicode_windows(line)
        else:
            ok, why = _type_clipboard(line)
        if not ok:
            return False, why
    return True, ""


# ─────────────────────────────────────────────────────────────────────────────
#  Execução de UM passo
# ─────────────────────────────────────────────────────────────────────────────


class _Aborted(Exception):
    """O usuário jogou o mouse no canto. A tarefa acaba, não só o passo."""


def _scroll_units(direction: str, amount: int) -> int:
    """Positivo sobe, negativo desce. No Windows a unidade crua é 1/120 de um
    clique da roda, então pedir 3 sem converter praticamente não move nada."""
    amount = max(1, min(50, abs(amount)))
    if sys.platform == "win32":
        amount *= 120
    return amount if direction == "up" else -amount


def _execute(action: str, d: dict) -> tuple[bool, str]:
    if not _PYAUTOGUI:
        return False, "pyautogui não está instalado"
    try:
        if action == "click":
            cx, cy = _to_click_coords(int(d["x"]), int(d["y"]))
            pyautogui.click(x=cx, y=cy, button=d.get("button", "left"))
        elif action == "move":
            cx, cy = _to_click_coords(int(d["x"]), int(d["y"]))
            pyautogui.moveTo(x=cx, y=cy)
        elif action == "type":
            text = str(d.get("text", ""))
            if not text:
                return False, "texto vazio"
            return _type_text(text)
        elif action == "key":
            combo = str(d.get("combo", "")).strip()
            keys = [k.strip() for k in combo.split("+") if k.strip()]
            if not keys:
                return False, "combo vazio"
            pyautogui.hotkey(*keys)
        elif action == "scroll":
            pyautogui.scroll(
                _scroll_units(str(d.get("direction", "down")), int(d.get("amount", 3)))
            )
        elif action == "wait":
            secs = float(d.get("seconds", 1.0))
            secs = max(0.0, min(WAIT_SECONDS_MAX, secs))
            time.sleep(secs)
        elif action == "screenshot":
            pass  # no-op: o loop recaptura no início do próximo passo
        else:
            return False, f"ação desconhecida: {action}"
        return True, ""
    except Exception as e:
        # Tratar o failsafe como "passo que falhou" fazia o loop seguir em
        # frente, com o usuário já puxando o freio.
        if type(e).__name__ == "FailSafeException":
            raise _Aborted from e
        return False, f"{type(e).__name__}: {e}"


# ─────────────────────────────────────────────────────────────────────────────
#  Janela ativa — apertar CONFIRMAR tira o foco do app em que se trabalhava
# ─────────────────────────────────────────────────────────────────────────────


def _active_window() -> tuple | None:
    """(handle, retângulo) da janela em foco; None fora do Windows."""
    if sys.platform != "win32":
        return None
    try:
        import win32gui

        handle = win32gui.GetForegroundWindow()
        return (handle, win32gui.GetWindowRect(handle)) if handle else None
    except Exception:
        return None


def _restore_window(window: tuple | None) -> bool:
    """Devolve o foco e confere. Sem isso, um alt+f4 confirmado no HUD fecharia
    o próprio JARVIS. True só se a mesma janela está em foco, no mesmo lugar."""
    if window is None:
        return False
    try:
        import win32gui

        win32gui.SetForegroundWindow(window[0])
    except Exception:
        pass  # a conferência abaixo é que decide
    time.sleep(0.4)
    return _active_window() == window


# ─────────────────────────────────────────────────────────────────────────────
#  Verificação do `done` — uma segunda opinião independente
# ─────────────────────────────────────────────────────────────────────────────


def _verify_done(
    goal: str, summary: str, png: bytes, size: tuple[int, int]
) -> tuple[bool | None, str]:
    """(True | False | None, motivo). None = ninguém conseguiu conferir, o que
    não é o mesmo que estar certo."""
    w, h = size
    prompt = (
        "O agente que trabalha nisto afirma ter concluído a tarefa.\n\n"
        f"TAREFA: {goal}\n"
        f"ALEGAÇÃO DO AGENTE: {summary}\n\n"
        f"Olhe a captura atual ({w}×{h} px). Responda SOMENTE com JSON:\n"
        '  {"verified": true,  "reason": "evidência visível do resultado"}\n'
        '  {"verified": false, "reason": "o que está faltando ou errado"}\n\n'
        '"verified" só pode ser true se a tela mostra evidência CLARA de\n'
        "conclusão. Se houver dúvida, false. Se a captura estiver em branco\n"
        "ou ilegível, false."
    )
    try:
        verdict = gemini.as_json(
            [_to_part(png), prompt],
            tier=gemini.SMART,
            timeout_ms=30_000,
        )
    except Exception as e:
        return None, f"verificação indisponível ({type(e).__name__})"
    if not isinstance(verdict, dict) or not isinstance(verdict.get("verified"), bool):
        return None, "a verificação não respondeu"
    return verdict["verified"], str(verdict.get("reason", ""))


# ─────────────────────────────────────────────────────────────────────────────
#  O loop
# ─────────────────────────────────────────────────────────────────────────────


def _sig(action: str, decision: dict) -> tuple:
    """Assinatura da ação para detecção de loop — ignora `reason`."""
    args = tuple(
        sorted(
            (k, str(v)) for k, v in decision.items() if k not in ("action", "reason")
        )
    )
    return (action, args)


def _confirm_step(
    action: str, decision: dict, why: str, goal: str, history: list, left: int, player
) -> str:
    """Estaciona o passo atrás do botão do HUD. Se o usuário confirmar, executa
    exatamente esse passo e continua a tarefa de onde parou."""
    if confirm.pending_title():
        return ask(
            "computer_use",
            "já existe uma confirmação esperando na tela — responda aquela primeiro",
            goal=goal,
        )

    window = _active_window()
    if window is None:
        # Sem saber qual janela estava em foco não há como voltar para ela
        # depois do clique em CONFIRMAR, e o passo cairia no lugar errado.
        return ask(
            "computer_use",
            f"o próximo passo {why}, e aqui eu não consigo fazê-lo com segurança. "
            "Faça esse passo você mesmo e me peça para continuar",
            goal=goal,
            steps_taken=len(history),
        )
    args = {
        k: v
        for k, v in decision.items()
        if k not in ("action", "reason", "destructive")
    }
    reason = str(decision.get("reason", "")).strip()

    def _resume() -> str:
        if _restore_window(window):
            result = _loop(goal, history, left, player, first=(action, decision))
        else:
            result = failed(
                "computer_use",
                "não consegui voltar para a janela certa depois da confirmação, "
                "então não executei o passo",
                goal=goal,
            )
        if player and hasattr(player, "request_say"):
            try:
                player.request_say(result)
            except Exception:
                pass
        return result

    return confirm.request(
        key="computer_use",
        title=f"computer_use: {action}",
        detail=f"{_mask(args)} — {why}. {reason}",
        run=_resume,
    )


def _loop(
    goal: str, history: list[dict], steps: int, player, first: tuple | None = None
) -> str:
    """Até `steps` passos. `first` é um passo que o usuário acabou de confirmar."""

    def _log(msg: str) -> None:
        if player:
            try:
                player.write_log(f"JARVIS: {msg}")
            except Exception:
                pass

    def _do(action: str, decision: dict) -> None:
        ok, detail = _execute(action, decision)
        args = {k: v for k, v in decision.items() if k not in ("action", "reason")}
        history.append(
            {
                "action": action,
                "args": args,
                "reason": str(decision.get("reason", "")).strip(),
                "ok": ok,
                "detail": detail,
            }
        )
        _log(
            f"computer_use: {action} {_mask(args)} "
            f"{'ok' if ok else 'FALHOU: ' + detail}"
        )

    last_sig: tuple | None = None
    same_count = 0
    t0 = time.monotonic()

    try:
        if first is not None:
            _do(*first)

        for i in range(steps):
            if time.monotonic() - t0 > TIMEOUT_S:
                return unverified(
                    "computer_use",
                    f"timeout de {int(TIMEOUT_S)}s",
                    goal=goal,
                    steps_taken=len(history),
                )

            try:
                png, size = _screenshot()
            except Exception as e:
                return failed("computer_use", f"não consegui capturar a tela: {e}")

            decision = gemini.as_json(
                [_to_part(png), _build_prompt(goal, history, size)],
                tier=gemini.SMART,
                timeout_ms=60_000,
            )

            if not isinstance(decision, dict) or "action" not in decision:
                return unverified(
                    "computer_use",
                    "o modelo não devolveu uma ação válida",
                    goal=goal,
                    steps_taken=len(history),
                )

            action = str(decision.get("action", "")).lower()

            # ── Fim declarado: verificamos antes de aceitar ─────────────────
            if action == "done":
                summary = str(decision.get("summary", "")).strip()
                verified, why = _verify_done(goal, summary or goal, png, size)
                if verified:
                    _log("objetivo cumprido.")
                    return done(
                        "computer_use",
                        goal=goal,
                        steps=len(history),
                        summary=summary or None,
                    )
                if verified is None:
                    return unverified(
                        "computer_use",
                        f"parece concluído, mas {why}",
                        goal=goal,
                        steps_taken=len(history),
                    )
                # Feedback volta no histórico e o loop continua.
                history.append(
                    {
                        "action": "done_claim",
                        "args": {"summary": summary},
                        "ok": False,
                        "detail": f"verificação falhou: {why}",
                    }
                )
                _log(f"tentei declarar concluído, verificação falhou: {why}")
                continue

            if action == "ask":
                question = (
                    str(decision.get("question", "")).strip()
                    or "preciso de mais informação"
                )
                return ask(
                    "computer_use", question, goal=goal, steps_taken=len(history)
                )

            # ── Ação destrutiva: só com o botão do HUD ──────────────────────
            danger = _is_dangerous(action, decision)
            if danger:
                return _confirm_step(
                    action, decision, danger, goal, history, steps - i - 1, player
                )

            # ── Detecção de loop em mesmo pixel ─────────────────────────────
            sig = _sig(action, decision)
            if sig == last_sig:
                same_count += 1
            else:
                same_count = 1
                last_sig = sig
            if same_count >= 3:
                return ask(
                    "computer_use",
                    f"travado: {same_count} tentativas idênticas de "
                    f"'{action}' sem progresso visível. Continuar tentando?",
                    goal=goal,
                    steps_taken=len(history),
                )

            _do(action, decision)
    except _Aborted:
        _log("parei: mouse no canto da tela.")
        return failed(
            "computer_use",
            "o usuário interrompeu jogando o mouse no canto da tela",
            goal=goal,
            steps_taken=len(history),
        )

    return unverified(
        "computer_use",
        "limite de passos atingido sem confirmar o objetivo",
        goal=goal,
        steps_taken=len(history),
    )


def run(parameters: dict, player=None, session_memory=None) -> str:
    goal = str(parameters.get("goal", "")).strip()
    if not goal:
        return failed("computer_use", "sem objetivo — diga o que fazer.")

    steps = int(parameters.get("max_steps") or MAX_STEPS_DEFAULT)
    return _loop(goal, [], max(1, min(steps, MAX_STEPS_HARD)), player)
