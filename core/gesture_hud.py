"""
core/gesture_hud.py — o que se vê na tela quando a mão está no controle.

Duas janelas pequenas, por cima de tudo, que o mouse atravessa:
  a mira .... em volta do cursor. Fecha conforme a pinça fecha, pulsa no clique, e
              fica laranja arrastando. O centro é vazio: nunca tampa o alvo.
  a mão ..... num canto, os 21 pontos em linhas de luz, com o nome do gesto. É como
              se descobre se a câmera está vendo.

Só existem enquanto os gestos estão ligados, e só desenham quando há mão. A imagem da
câmera nunca chega aqui: só os pontos.
"""

from __future__ import annotations

import time
from typing import Callable

from PyQt6.QtCore import QObject, QPoint, QPointF, QRectF, Qt, QTimer
from PyQt6.QtGui import (QBrush, QColor, QCursor, QFont, QGuiApplication, QPainter, QPen,
                         QPolygonF, QRadialGradient)
from PyQt6.QtWidgets import QWidget

LABELS = {
    "move": "MOVER", "pinch": "CLIQUE", "drag": "ARRASTAR", "scroll": "ROLAR",
    "swipe": "JANELAS", "zoom": "ZOOM", "volume": "VOLUME", "play": "TOCAR / PAUSAR",
    "routine": "ROTINA", "fist": "SOLTAR",
}
_BONES = ((0, 1, 2, 3, 4), (0, 5, 6, 7, 8), (5, 9, 10, 11, 12), (9, 13, 14, 15, 16),
          (13, 17, 18, 19, 20), (0, 17))
_HOLD_S = 1.0      # a mão some da câmera: o painel espera isto antes de sumir


def _with(colour: QColor, alpha: float) -> QColor:
    c = QColor(colour)
    c.setAlpha(int(max(0, min(255, alpha))))
    return c


class _Glass(QWidget):
    """Uma janela que não recebe clique, não pega o foco e não aparece na barra."""

    def __init__(self, width: int, height: int):
        super().__init__(
            None,
            Qt.WindowType.Tool
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.WindowTransparentForInput
            | Qt.WindowType.WindowDoesNotAcceptFocus,
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WidgetAttribute.WA_QuitOnClose, False)
        self.setFixedSize(width, height)


class Reticle(_Glass):
    SIZE = 128

    def __init__(self, hud: "GestureHud"):
        super().__init__(self.SIZE, self.SIZE)
        self._hud = hud
        self._turn = 0.0
        self._gap = 0.0          # a pinça na tela segue a da mão com suavidade
        self._pulses: list[float] = []

    def pulse(self) -> None:
        self._pulses.append(time.monotonic())

    def advance(self, dt: float) -> None:
        self._turn = (self._turn + dt * (150 if self._hud.mode == "drag" else 45)) % 360
        self._gap += (self._hud.progress - self._gap) * min(1.0, dt * 18)
        now = time.monotonic()
        self._pulses = [p for p in self._pulses if now - p < 0.45]
        spot = self._hud.cursor()
        self.move(spot - QPoint(self.SIZE // 2, self.SIZE // 2))
        self.update()

    def paintEvent(self, _):
        p = QPainter(self)
        if not p.isActive():
            return
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        main, hot, _bg = self._hud.colours()
        mode = self._hud.mode
        busy = mode in ("pinch", "drag")
        colour = hot if busy else main
        c = QPointF(self.SIZE / 2, self.SIZE / 2)
        p.setBrush(Qt.BrushStyle.NoBrush)

        def ring(radius: float, width: float, alpha: float, pieces: int, fill: float,
                 turn: float) -> None:
            box = QRectF(c.x() - radius, c.y() - radius, 2 * radius, 2 * radius)
            p.setPen(QPen(_with(colour, alpha), width, cap=Qt.PenCapStyle.FlatCap))
            for i in range(pieces):
                start = turn + i * 360 / pieces
                p.drawArc(box, int(start * 16), int(360 / pieces * fill * 16))

        closed = 1.0 if busy else self._gap
        ring(38, 1.4, 120, 3, 0.62, self._turn)
        ring(44, 1.0, 70, 24, 0.35, -self._turn * 0.5)
        # As duas metades da pinça: longe uma da outra, até se tocarem no clique.
        ring(30 - 12 * closed, 2.6, 150 + 105 * closed, 2, 0.30 + 0.62 * closed,
             90 - (0.30 + 0.62 * closed) * 90)
        for born in self._pulses:
            k = (time.monotonic() - born) / 0.45
            ring(18 + 42 * k, 2.4 * (1 - k) + 0.4, 220 * (1 - k), 1, 1.0, 0)
        if mode not in ("move", "pinch", "idle"):
            p.setFont(self._hud.font(7))
            p.setPen(_with(colour, 235))
            p.drawText(QRectF(0, self.SIZE - 15, self.SIZE, 14),
                       Qt.AlignmentFlag.AlignCenter, LABELS.get(mode, ""))
        p.end()


class HandPanel(_Glass):
    WIDTH, HEIGHT = 190, 214

    def __init__(self, hud: "GestureHud"):
        super().__init__(self.WIDTH, self.HEIGHT)
        self._hud = hud
        self.fade = 1.0

    def dock(self) -> None:
        """Canto de baixo à esquerda: o da direita é do mini-Jarvis."""
        area = QGuiApplication.primaryScreen().availableGeometry()
        self.move(area.left() + 24, area.bottom() - self.HEIGHT - 24)

    def paintEvent(self, _):
        p = QPainter(self)
        if not p.isActive():
            return
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setOpacity(self.fade)
        hud = self._hud
        main, hot, bg = hud.colours()
        colour = hot if hud.mode in ("pinch", "drag") or not hud.engaged else main
        r = self.WIDTH / 2 - 4
        c = QPointF(self.WIDTH / 2, self.WIDTH / 2)
        glow = QRadialGradient(c, r)
        glow.setColorAt(0, _with(bg, 215))
        glow.setColorAt(0.8, _with(bg, 190))
        glow.setColorAt(1, _with(main, 50))
        p.setBrush(QBrush(glow))
        p.setPen(QPen(_with(colour, 110), 1.2))
        p.drawEllipse(c, r, r)
        p.setBrush(Qt.BrushStyle.NoBrush)
        if hud.progress > 0.02 and hud.mode in ("idle", "fist", "play", "routine"):
            p.setPen(QPen(_with(colour, 230), 3.2, cap=Qt.PenCapStyle.RoundCap))
            p.drawArc(QRectF(c.x() - r + 3, c.y() - r + 3, 2 * r - 6, 2 * r - 6),
                      90 * 16, -int(360 * 16 * hud.progress))

        if hud.hand:
            scale = r * 0.0052  # os pontos vêm em centésimos de palma
            dots = [QPointF(c.x() + hud.hand[i] * scale, c.y() + 8 + hud.hand[i + 1] * scale)
                    for i in range(0, 42, 2)]
            for width, alpha in ((5.5, 45), (1.6, 225)):
                p.setPen(QPen(_with(colour, alpha), width, cap=Qt.PenCapStyle.RoundCap,
                              join=Qt.PenJoinStyle.RoundJoin))
                for bone in _BONES:
                    p.drawPolyline(QPolygonF([dots[i] for i in bone]))
            p.setPen(Qt.PenStyle.NoPen)
            for i, dot in enumerate(dots):
                tip = i in (4, 8, 12, 16, 20)
                p.setBrush(_with(hot if i in (4, 8) else colour, 255 if tip else 170))
                p.drawEllipse(dot, 3.2 if tip else 1.9, 3.2 if tip else 1.9)

        p.setFont(hud.font(8))
        p.setPen(_with(colour, 240))
        p.drawText(QRectF(0, self.HEIGHT - 22, self.WIDTH, 18),
                   Qt.AlignmentFlag.AlignCenter, hud.label())
        p.end()


class GestureHud(QObject):
    """As duas janelas, e o estado que elas mostram. Vive na thread da interface."""

    def __init__(self, colours: Callable[[], tuple[QColor, QColor, QColor]], font_name: str):
        super().__init__()
        self.colours = colours
        self._font_name = font_name
        self.engaged = self.practice = self.show_panel = False
        self.mode, self.progress, self.hand = "idle", 0.0, None
        self._at = None
        self._seen = 0.0
        self._last = time.perf_counter()
        self.reticle, self.panel = Reticle(self), HandPanel(self)
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)

    def font(self, size: int) -> QFont:
        f = QFont(self._font_name, size, QFont.Weight.Bold)
        f.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, 1.2)
        return f

    def label(self) -> str:
        if self.engaged:
            text = LABELS.get(self.mode, "")
        elif self.progress > 0:
            text = "ASSUMINDO…"
        else:
            text = "MOSTRE A PALMA" if self.hand else "PROCURANDO A MÃO"
        return f"TREINO · {text}" if self.practice else text

    def cursor(self) -> QPoint:
        if self.practice and self._at:
            # No treino o cursor de verdade não anda: a mira anda sozinha.
            area = QGuiApplication.primaryScreen().geometry()
            return QPoint(area.left() + round(self._at[0] * area.width()),
                          area.top() + round(self._at[1] * area.height()))
        return QCursor.pos()

    def update_state(self, state: dict, show_panel: bool = True) -> None:
        if not state.get("running"):
            self.close()
            return
        self.practice, self.show_panel = bool(state.get("practice")), show_panel
        self.engaged = bool(state.get("on"))
        self.mode = state.get("mode") or "idle"
        self.progress = float(state.get("p") or 0.0)
        hand = state.get("hand")
        self.hand = hand if isinstance(hand, list) and len(hand) == 42 else None
        self._at = state.get("at")
        for event in state.get("events") or ():
            if event[0] in ("down", "right", "engaged"):
                self.reticle.pulse()
        if self.hand:
            self._seen = time.monotonic()
            self.panel.fade = 1.0
        if self.show_panel and self.hand and not self.panel.isVisible():
            self.panel.dock()
            self.panel.show()
        if self.engaged and not self.reticle.isVisible():
            self.reticle.advance(0.0)
            self.reticle.show()
        if self.panel.isVisible():
            self.panel.update()
        if not self._timer.isActive() and (self.engaged or self.panel.isVisible()):
            self._last = time.perf_counter()
            self._timer.start(16)

    def _tick(self) -> None:
        now = time.perf_counter()
        dt, self._last = min(0.1, now - self._last), now
        if self.engaged:
            self.reticle.advance(dt)
        elif self.reticle.isVisible():
            self.reticle.hide()
        gone = time.monotonic() - self._seen
        if self.panel.isVisible() and gone > _HOLD_S:
            self.panel.fade = 1 - (gone - _HOLD_S) / 0.4
            if self.panel.fade <= 0:
                self.panel.hide()
            else:
                self.panel.update()
        if not self.engaged and not self.panel.isVisible():
            self._timer.stop()  # nada na tela: nada para fazer

    def close(self) -> None:
        self._timer.stop()
        self.engaged, self.hand, self.mode, self.progress = False, None, "idle", 0.0
        self.reticle.hide()
        self.panel.hide()

