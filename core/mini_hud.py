"""
core/mini_hud.py — o núcleo pequeno, flutuando enquanto a janela está minimizada.

Arrasta com o mouse, um clique traz a janela de volta, o botão direito abre o menu.
Mostra o mesmo estado do HUD grande (a cor, a voz), e fica laranja piscando quando há
um pedido de confirmação esperando na janela que você não está vendo.

Só existe enquanto a janela grande está escondida, que é quando ela não desenha nada:
nunca há dois núcleos sendo pintados. E desenha menos quadros que o grande.
"""

from __future__ import annotations

from typing import Callable

from PyQt6.QtCore import QPoint, QPointF, Qt, QTimer
from PyQt6.QtGui import QBrush, QColor, QGuiApplication, QPainter, QPen, QRadialGradient
from PyQt6.QtWidgets import QMenu, QWidget

from core.holo_core import HoloCore

SIZE = 156
_BUSY_MS, _IDLE_MS = 40, 66


class MiniHud(QWidget):
    def __init__(self, hud, background: Callable[[], QColor], restore: Callable[[], None],
                 toggle_mute: Callable[[], None], needs_answer: Callable[[], bool],
                 menu_style: Callable[[], str]):
        super().__init__(
            None,
            Qt.WindowType.Tool
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.WindowDoesNotAcceptFocus,
        )
        self._hud = hud
        self._background = background
        self._restore = restore
        self._toggle_mute = toggle_mute
        self._needs_answer = needs_answer
        self._menu_style = menu_style
        self._core = HoloCore()
        self._core.skip_boot()
        self._pressed: QPoint | None = None
        self._moved = False
        self._blink = 0

        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        # Aparecer não pode tirar o foco do programa em que a pessoa está.
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        # Nem segurar o JARVIS aberto depois que a janela grande fechar.
        self.setAttribute(Qt.WidgetAttribute.WA_QuitOnClose, False)
        self.setFixedSize(SIZE, SIZE)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip("JARVIS — clique para abrir, arraste para mover")

        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)

    # ── mostrar e esconder ───────────────────────────────────────────────────

    def appear(self) -> None:
        from memory.config_manager import get_mini_position

        area = QGuiApplication.primaryScreen().availableGeometry()
        saved = get_mini_position()
        spot = QPoint(*saved) if saved else QPoint(area.right() - SIZE - 24,
                                                   area.bottom() - SIZE - 24)
        # Um monitor desligado desde a última vez não pode esconder o mini.
        centre = spot + QPoint(SIZE // 2, SIZE // 2)
        if not any(s.availableGeometry().contains(centre) for s in QGuiApplication.screens()):
            spot = QPoint(area.right() - SIZE - 24, area.bottom() - SIZE - 24)
        self.move(spot)
        self._timer.start(_IDLE_MS)
        self.show()

    def hideEvent(self, e):
        self._timer.stop()
        super().hideEvent(e)

    # ── quadro ───────────────────────────────────────────────────────────────

    def _tick(self) -> None:
        hud = self._hud
        dt = self._timer.interval() / 1000
        self._core.step(dt, hud._amp_disp, speaking=hud.speaking, muted=hud.muted,
                        state=hud.state)
        self._blink += 1
        active = hud.speaking or hud._amp_disp > 0.02 or self._needs_answer()
        wanted = _BUSY_MS if active else _IDLE_MS
        if self._timer.interval() != wanted:
            self._timer.setInterval(wanted)
        self.update()

    def paintEvent(self, _):
        p = QPainter(self)
        if not p.isActive():
            return
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        hud, c, r = self._hud, SIZE / 2, SIZE / 2 - 6
        main, acc = hud._core_colours()
        asking = self._needs_answer()
        if asking:
            main = acc = QColor("#ff6b00")
        bg = self._background()

        disc = QRadialGradient(c, c, r)
        for at, k in ((0.0, 0.22), (0.6, 0.10), (1.0, 0.05)):
            tone = QColor(
                *(int(b + (m - b) * k) for b, m in zip(bg.getRgb()[:3], main.getRgb()[:3])))
            tone.setAlpha(238)
            disc.setColorAt(at, tone)
        edge = QColor(main)
        edge.setAlpha(255 if asking and self._blink % 16 < 8 else 150)
        p.setBrush(QBrush(disc))
        p.setPen(QPen(edge, 3.0 if asking else 1.4))
        p.drawEllipse(QPointF(c, c), r, r)
        self._core.paint(p, c, c, r, main, acc, bg, hud._amp_disp, hud.speaking,
                         hud.muted, hud.state)
        p.end()

    # ── mouse ────────────────────────────────────────────────────────────────

    def mousePressEvent(self, e):
        if e.button() == Qt.MouseButton.LeftButton:
            self._pressed = e.globalPosition().toPoint() - self.pos()
            self._moved = False

    def mouseMoveEvent(self, e):
        if self._pressed is None:
            return
        target = e.globalPosition().toPoint() - self._pressed
        if self._moved or (target - self.pos()).manhattanLength() > 5:
            self._moved = True
            self.move(target)

    def mouseReleaseEvent(self, e):
        if e.button() != Qt.MouseButton.LeftButton or self._pressed is None:
            return
        self._pressed = None
        if self._moved:
            from memory.config_manager import save_mini_position

            save_mini_position(self.x(), self.y())
        else:
            self._restore()

    def contextMenuEvent(self, e):
        menu = QMenu(self)
        menu.setStyleSheet(self._menu_style())
        menu.addAction("Abrir o JARVIS", self._restore)
        menu.addAction("Ativar microfone" if self._hud.muted else "Silenciar microfone",
                       self._toggle_mute)
        menu.addAction("Esconder até a próxima vez", self.hide)
        menu.exec(e.globalPos())
