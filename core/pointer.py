"""
core/pointer.py — mouse e atalhos para o controle por gestos.

Por que não o pyautogui: ele espera 0,1 s depois de cada comando, encerra tudo se o
cursor encostar num canto da tela (aqui, encostar no canto é normal) e não sabe em
que monitor está. No Windows isto fala direto com o sistema; fora dele, usa o
pyautogui com essas travas desligadas.

As posições são em pixels de verdade, contando todos os monitores.
"""

from __future__ import annotations

import sys

_LEFT, _RIGHT = (0x0002, 0x0004), (0x0008, 0x0010)   # aperta, solta
_WHEEL, _HWHEEL = 0x0800, 0x1000
_KEY_UP, _EXTENDED = 0x0002, 0x0001
_ALT, _CTRL, _WIN, _TAB, _D = 0x12, 0x11, 0x5B, 0x09, 0x44
_VOLUME_UP, _VOLUME_DOWN, _PLAY = 0xAF, 0xAE, 0xB3
_KEYS = {
    "tasks": (_WIN, _TAB), "desktop": (_WIN, _D), "switch": (_ALT, _TAB), "play": (_PLAY,),
}
_GUI_KEYS = {"tasks": ("win", "tab"), "desktop": ("win", "d"), "switch": ("alt", "tab"),
             "play": ("playpause",)}


def _windows() -> bool:
    return sys.platform == "win32"


def _structs():
    """As estruturas do SendInput, com o tamanho de cada campo escrito: os apelidos do
    ctypes mudam de tamanho fora do Windows, e aí não daria para testar."""
    import ctypes
    from ctypes import c_int32, c_size_t, c_uint16, c_uint32

    class Mouse(ctypes.Structure):
        _fields_ = [("dx", c_int32), ("dy", c_int32), ("data", c_uint32), ("flags", c_uint32),
                    ("time", c_uint32), ("extra", c_size_t)]

    class Keyboard(ctypes.Structure):
        _fields_ = [("vk", c_uint16), ("scan", c_uint16), ("flags", c_uint32),
                    ("time", c_uint32), ("extra", c_size_t)]

    class Either(ctypes.Union):
        _fields_ = [("mi", Mouse), ("ki", Keyboard)]

    class Input(ctypes.Structure):
        _fields_ = [("type", c_uint32), ("u", Either)]

    return ctypes, Mouse, Keyboard, Either, Input


def _send(events: list[tuple]) -> bool:
    """("mouse", flags, data) ou ("key", tecla, flags). Tudo de uma vez: nada que a
    pessoa digite entra no meio de um atalho."""
    ctypes, Mouse, Keyboard, Either, Input = _structs()
    items = [
        Input(0, Either(mi=Mouse(0, 0, e[2] & 0xFFFFFFFF, e[1], 0, 0))) if e[0] == "mouse"
        else Input(1, Either(ki=Keyboard(e[1], 0, e[2], 0, 0)))
        for e in events
    ]
    batch = (Input * len(items))(*items)
    return ctypes.windll.user32.SendInput(len(items), batch, ctypes.sizeof(Input)) == len(items)


def _gui():
    import pyautogui

    pyautogui.PAUSE, pyautogui.FAILSAFE = 0, False
    return pyautogui


def prepare() -> None:
    """Uma vez, antes de tudo: sem isto o Windows entrega posições "encolhidas" em
    telas com escala de 125% ou 150%."""
    if _windows():
        import ctypes

        try:
            ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
        except (AttributeError, OSError):
            try:
                ctypes.windll.shcore.SetProcessDpiAwareness(2)
            except (AttributeError, OSError):
                pass


def position() -> tuple[int, int] | None:
    """None quando o Windows não deixa saber (tela bloqueada, pedido de administrador)."""
    if _windows():
        import ctypes
        from ctypes import wintypes

        p = wintypes.POINT()
        return (p.x, p.y) if ctypes.windll.user32.GetCursorPos(ctypes.byref(p)) else None
    p = _gui().position()
    return int(p[0]), int(p[1])


def move(x: float, y: float) -> None:
    if _windows():
        import ctypes

        ctypes.windll.user32.SetCursorPos(round(x), round(y))
    else:
        _gui().moveTo(round(x), round(y), _pause=False)


def area(everything: bool = False) -> tuple[int, int, int, int]:
    """(esquerda, topo, largura, altura) do monitor onde está o cursor, ou de todos."""
    if not _windows():
        return (0, 0, *map(int, _gui().size()))
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    if everything:
        return tuple(user32.GetSystemMetrics(i) for i in (76, 77, 78, 79))

    class Info(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("monitor", wintypes.RECT),
                    ("work", wintypes.RECT), ("flags", wintypes.DWORD)]

    user32.MonitorFromPoint.restype = ctypes.c_void_p
    user32.MonitorFromPoint.argtypes = [wintypes.POINT, wintypes.DWORD]
    user32.GetMonitorInfoW.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    info = Info(ctypes.sizeof(Info))
    where = position() or (0, 0)
    user32.GetMonitorInfoW(user32.MonitorFromPoint(wintypes.POINT(*where), 2),
                           ctypes.byref(info))
    r = info.monitor
    return r.left, r.top, r.right - r.left, r.bottom - r.top


def button(press: bool) -> None:
    if _windows():
        _send([("mouse", _LEFT[0 if press else 1], 0)])
    else:
        (_gui().mouseDown if press else _gui().mouseUp)(_pause=False)


def right_click() -> None:
    if _windows():
        _send([("mouse", _RIGHT[0], 0), ("mouse", _RIGHT[1], 0)])
    else:
        _gui().click(button="right", _pause=False)


def scroll(steps: int, sideways: bool = False) -> None:
    if _windows():
        _send([("mouse", _HWHEEL if sideways else _WHEEL, steps * 120)])
    else:
        (_gui().hscroll if sideways else _gui().scroll)(steps, _pause=False)


def zoom(steps: int) -> None:
    """Ctrl + roda do mouse, que é zoom em quase todo programa."""
    if _windows():
        _send([("key", _CTRL, 0), ("mouse", _WHEEL, steps * 120), ("key", _CTRL, _KEY_UP)])
    else:
        gui = _gui()
        gui.keyDown("ctrl", _pause=False)
        gui.scroll(steps, _pause=False)
        gui.keyUp("ctrl", _pause=False)


def volume(steps: int) -> None:
    if _windows():
        key = _VOLUME_UP if steps > 0 else _VOLUME_DOWN
        _send([("key", key, _EXTENDED | up) for _ in range(abs(steps)) for up in (0, _KEY_UP)])
    else:
        _gui().press("volumeup" if steps > 0 else "volumedown", presses=abs(steps), _pause=False)


def shortcut(name: str) -> None:
    if _windows():
        keys = _KEYS[name]
        _send([("key", k, 0) for k in keys] + [("key", k, _KEY_UP) for k in reversed(keys)])
    else:
        _gui().hotkey(*_GUI_KEYS[name], _pause=False)
