"""
core/screen_grab.py — fotografar a tela para o modelo olhar.

Usado por plugins/screen_reader.py e plugins/computer_use.py. Os dois gravavam PNG
com `optimize=True`: 390 ms por captura em duas telas Full HD, a cada passo. JPEG 90
sem perda de cor (4:4:4) leva 18 ms, tem metade do tamanho e o texto continua nítido.
"""

from __future__ import annotations

import io
import os
import sys

MIME = "image/jpeg"


def grab(sct, area: dict):
    """Um pedaço da tela como imagem do Pillow. `sct` é um mss aberto."""
    from PIL import Image

    raw = sct.grab(area)
    return Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")


def encode(image) -> bytes:
    out = io.BytesIO()
    image.save(out, format="JPEG", quality=90, subsampling=0)
    return out.getvalue()


def to_part(data: bytes):
    from google.genai import types

    return types.Part.from_bytes(data=data, mime_type=MIME)


def front_window() -> tuple[dict, str] | None:
    """(área, título) da janela que a pessoa está usando, pulando as do próprio
    JARVIS. None fora do Windows ou se não der para saber."""
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        import win32con
        import win32gui
        import win32process

        dwm = ctypes.windll.dwmapi
        handle = win32gui.GetTopWindow(0)
        while handle:
            this, handle = handle, win32gui.GetWindow(handle, win32con.GW_HWNDNEXT)
            title = win32gui.GetWindowText(this)
            if not title or not win32gui.IsWindowVisible(this) or win32gui.IsIconic(this):
                continue
            if title == "Program Manager":  # a área de trabalho: não há janela aberta
                return None
            if win32process.GetWindowThreadProcessId(this)[1] == os.getpid():
                continue
            hwnd = wintypes.HWND(this)
            hidden = wintypes.DWORD()  # apps da Loja ficam "visíveis" mesmo fechados
            dwm.DwmGetWindowAttribute(hwnd, 14, ctypes.byref(hidden), ctypes.sizeof(hidden))
            if hidden.value:
                continue
            box = wintypes.RECT()  # a moldura de verdade, sem a sombra em volta
            if dwm.DwmGetWindowAttribute(hwnd, 9, ctypes.byref(box), ctypes.sizeof(box)):
                continue
            width, height = box.right - box.left, box.bottom - box.top
            if width >= 120 and height >= 60:
                return ({"left": box.left, "top": box.top, "width": width,
                         "height": height}, title)
    except Exception as e:
        print(f"[ScreenGrab] {type(e).__name__}: {e}")
    return None
