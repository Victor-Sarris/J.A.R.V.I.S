"""
core/keys.py — digitar e rolar de um jeito que funciona fora do inglês.

pyautogui.write() só conhece ASCII e PULA o resto sem avisar: "ação" vira "ao" e
a chamada devolve sucesso. Em teclado ABNT2, ' " ~ ^ ` são teclas mortas e também
saem errado. E no Windows a rolagem dele é em 1/120 de clique da roda, então
"role 3" não move nada.

Tudo que digita um texto do usuário ou do modelo passa por aqui.
"""

from __future__ import annotations

import ctypes
import re
import sys
import time

from core.lazyimport import LazyModule, installed


def _configure(module) -> None:
    module.FAILSAFE = True
    module.PAUSE = 0.05


pyautogui = LazyModule("pyautogui", _configure)

# O que o pyautogui digita certo em qualquer layout. O resto vai como Unicode.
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


def type_text(text: str) -> tuple[bool, str]:
    """Digita na janela em foco. (True, "") ou (False, motivo)."""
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


def scroll_units(direction: str, amount: int, limit: int = 50) -> int:
    """Cliques da roda → o número que o pyautogui espera. Positivo é para cima
    (ou para a direita)."""
    amount = max(1, min(limit, abs(int(amount))))
    if sys.platform == "win32":
        amount *= 120
    return amount if direction in ("up", "right") else -amount
