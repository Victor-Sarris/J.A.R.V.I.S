"""core/holo_core.py

Núcleo holográfico do HUD: uma malha esférica viva dentro de anéis de giroscópio,
cercada por um painel de instrumentos.

O QUE CADA PARTE DIZ
    malha          a voz. Parada, respira; com som, se deforma no volume real
    barras         o nível de áudio, ao redor da malha
    anéis 3D       o estado. Devagar em espera, rápido pensando
    arcos laterais CPU (esquerda) e memória (direita), medidas de verdade
    cor            ciano em espera, âmbar falando, dourado pensando, vermelho mudo

COMO CABE NO ORÇAMENTO
    É QPainter em software, sem GPU, e roda o dia inteiro num app que divide a
    máquina com tudo mais. Então:
      - tudo que não se mexe (fundo, régua, molduras, trilhos) é desenhado uma
        vez num pixmap opaco e copiado por quadro
      - os brilhos são sprites prontos; gradiente radial por quadro era o que
        mais pesava no núcleo anterior
      - as linhas saem em lotes, um drawLines por tom, com as cores já misturadas
        ao fundo: o caminho opaco do rasterizador é bem mais rápido
      - a geometria 3D é uma multiplicação de matriz no numpy

Mesma interface do InterstellarCore (`step` / `paint`), mais `paint_background`.
"""

from __future__ import annotations

import math

import numpy as np
from PyQt6.QtCore import QLineF, QPointF, QRectF, Qt
from PyQt6.QtGui import (
    QBrush,
    QColor,
    QFont,
    QPainter,
    QPen,
    QPixmap,
    QPolygonF,
    QRadialGradient,
)

_BUSY = ("THINKING", "PROCESSING")
_BOOT_SECONDS = 2.8

# Em que segundo da abertura cada parte começa a se montar.
_STAGE = {"dial": 0.0, "rings": 0.35, "gyro": 0.8, "mesh": 1.15, "bars": 1.55, "name": 1.8}
_STAGE_SECONDS = 0.95


def _mix(a: QColor, b: QColor, k: float) -> QColor:
    k = 0.0 if k < 0.0 else 1.0 if k > 1.0 else k
    return QColor(
        int(a.red() + (b.red() - a.red()) * k),
        int(a.green() + (b.green() - a.green()) * k),
        int(a.blue() + (b.blue() - a.blue()) * k),
    )


def _rotation(x: float, y: float, z: float) -> np.ndarray:
    cx, sx, cy, sy, cz, sz = (
        math.cos(x), math.sin(x), math.cos(y), math.sin(y), math.cos(z), math.sin(z),
    )
    return np.array(
        [
            [cy * cz, sx * sy * cz - cx * sz, cx * sy * cz + sx * sz],
            [cy * sz, sx * sy * sz + cx * cz, cx * sy * sz - sx * cz],
            [-sy, sx * cy, cx * cy],
        ]
    )


class HoloCore:
    _N_POINTS = 110
    _N_BARS = 72
    _N_TICKS = 120

    def __init__(self, font_family: str = "Courier New") -> None:
        self.font_family = font_family
        self._t = 0.0
        self._spin = 0.0
        self._boot = 0.0
        self._pulse = 0.0
        self._last_state = None
        self._energy = 0.0  # 0 parado .. 1 ocupado; suaviza a troca de estado
        self._load = [0.0, 0.0]  # CPU e memória exibidas
        self._load_target = [0.0, 0.0]

        self._bg: QPixmap | None = None
        self._bg_key = None
        self._glow: dict[tuple, QPixmap] = {}

        # Pontos bem distribuídos na esfera (espiral de Fibonacci), cada um
        # ligado aos vizinhos mais próximos: a malha.
        n = self._N_POINTS
        i = np.arange(n) + 0.5
        phi = np.arccos(1.0 - 2.0 * i / n)
        theta = math.pi * (1.0 + math.sqrt(5.0)) * i
        self._points = np.stack(
            [np.cos(theta) * np.sin(phi), np.cos(phi), np.sin(theta) * np.sin(phi)], 1
        )
        gap = ((self._points[:, None] - self._points[None]) ** 2).sum(-1)
        near = np.argsort(gap, 1)[:, 1:4]
        edges = {tuple(sorted((a, int(b)))) for a in range(n) for b in near[a]}
        self._edges = np.array(sorted(edges))

        bars = np.arange(self._N_BARS) * (math.tau / self._N_BARS)
        self._bars = np.stack([np.cos(bars), np.sin(bars)], 1)
        self._bar_phase = np.arange(self._N_BARS) * 0.42
        ticks = np.arange(self._N_TICKS) * (math.tau / self._N_TICKS)
        self._ticks = ticks[np.arange(self._N_TICKS) % 10 < 7]  # blocos com vãos

    # ── estado ────────────────────────────────────────────────────────────────

    def set_load(self, cpu: float, mem: float) -> None:
        """CPU e memória, 0–100."""
        self._load_target = [
            min(1.0, max(0.0, cpu / 100.0)), min(1.0, max(0.0, mem / 100.0)),
        ]

    def step(self, dt: float, amp: float, speaking: bool, muted: bool, state: str) -> None:
        dt = min(0.10, max(0.0, float(dt)))
        busy = state in _BUSY and not muted
        goal = 1.0 if busy else 0.55 if speaking and not muted else 0.0
        self._energy += (goal - self._energy) * min(1.0, dt * 3.5)
        self._t += dt
        # Integrado, não calculado do relógio: mudar a velocidade de um ângulo
        # absoluto faria os anéis pularem a cada troca de estado.
        self._spin += dt * (0.35 if muted else 1.0 + 2.2 * self._energy)
        self._boot = min(_BOOT_SECONDS, self._boot + dt)
        key = (state, speaking, muted)
        if key != self._last_state:
            if self._last_state is not None:
                self._pulse = 1.0
            self._last_state = key
        self._pulse = max(0.0, self._pulse - dt * 1.5)
        for i in (0, 1):
            self._load[i] += (self._load_target[i] - self._load[i]) * min(1.0, dt * 2.5)

    def skip_boot(self) -> None:
        """Já montado, sem a abertura."""
        self._boot = _BOOT_SECONDS

    @property
    def booting(self) -> bool:
        return self._boot < _BOOT_SECONDS

    def _stage(self, name: str) -> float:
        """0 antes da vez desta parte, 1 depois de montada."""
        if self._boot >= _BOOT_SECONDS:
            return 1.0
        k = (self._boot - _STAGE[name]) / _STAGE_SECONDS
        k = 0.0 if k < 0.0 else 1.0 if k > 1.0 else k
        return 1.0 - (1.0 - k) ** 3

    # ── camada parada ─────────────────────────────────────────────────────────

    def paint_background(
        self, p: QPainter, W: int, H: int, cx: float, cy: float, r: float,
        main: QColor, bg: QColor,
    ) -> None:
        """Fundo inteiro do HUD, num blit. Refeito só se tamanho ou cor mudam."""
        dpr = p.device().devicePixelRatioF()
        key = (W, H, round(cx, 1), round(cy, 1), round(r, 1), main.rgb(), bg.rgb(), dpr)
        if self._bg is None or key != self._bg_key:
            self._bg = self._make_background(W, H, cx, cy, r, main, bg, dpr)
            self._bg_key = key
        p.drawPixmap(0, 0, self._bg)
        dial = self._stage("dial")
        if dial < 1.0:  # só nos primeiros segundos: surge do escuro
            veil = QColor(bg)
            veil.setAlpha(int(255 * (1.0 - dial)))
            p.fillRect(QRectF(0, 0, W, H), veil)

    def _make_background(self, W, H, cx, cy, r, main, bg, dpr) -> QPixmap:
        pm = QPixmap(max(1, round(W * dpr)), max(1, round(H * dpr)))
        pm.setDevicePixelRatio(dpr)
        pm.fill(bg)
        p = QPainter(pm)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)

        def ink(k: float) -> QColor:
            return _mix(bg, main, k)

        # Luz ambiente
        glow = QRadialGradient(cx, cy, max(W, H) * 0.62)
        for at, k in ((0.0, 0.20), (0.30, 0.11), (0.65, 0.035), (1.0, 0.0)):
            glow.setColorAt(at, ink(k))
        p.fillRect(QRectF(0, 0, W, H), QBrush(glow))

        # Malha de hexágonos, sumindo para o centro para não brigar com o núcleo
        side = 22.0
        dx, dy = side * math.sqrt(3), side * 1.5
        reach = math.hypot(W, H) / 2
        shades: dict[int, list[QLineF]] = {}
        for row in range(int(H / dy) + 2):
            for col in range(int(W / dx) + 2):
                x = col * dx + (dx / 2 if row % 2 else 0)
                y = row * dy
                d = math.hypot(x - cx, y - cy)
                k = int(max(0.0, (d - r * 0.95) / max(1.0, reach - r * 0.95)) * 6)
                if d < r * 1.04 or k < 0:
                    continue
                lines = shades.setdefault(k, [])
                for a in (-90, -30, 30):  # metade dos lados: a outra é do vizinho
                    a0, a1 = math.radians(a), math.radians(a + 60)
                    lines.append(QLineF(
                        x + side * math.cos(a0), y + side * math.sin(a0),
                        x + side * math.cos(a1), y + side * math.sin(a1)))
        for k, lines in shades.items():
            p.setPen(QPen(_mix(ink(0.05), ink(0.16), k / 6), 1))
            p.drawLines(lines)

        # Mira, interrompida no núcleo
        p.setPen(QPen(ink(0.20), 1))
        p.drawLine(QLineF(0, cy, cx - r * 1.06, cy))
        p.drawLine(QLineF(cx + r * 1.06, cy, W, cy))
        m = 14.0
        arm = min(W, H) * 0.06
        for sx, sy, x, y in ((1, 1, m, m), (-1, 1, W - m, m),
                             (1, -1, m, H - m), (-1, -1, W - m, H - m)):
            p.setPen(QPen(ink(0.60), 2))
            p.drawPolyline(QPolygonF([
                QPointF(x + sx * arm, y), QPointF(x + sx * 9, y),
                QPointF(x, y + sy * 9), QPointF(x, y + sy * arm)]))
            p.setPen(QPen(ink(0.25), 1))
            p.drawLine(QLineF(x + sx * (arm + 6), y, x + sx * (arm + 30), y))

        # Disco do instrumento: um tom mais escuro que o ambiente dá profundidade
        disc = QRadialGradient(cx, cy, r)
        for at, k in ((0.0, 0.17), (0.45, 0.10), (0.85, 0.045), (1.0, 0.075)):
            disc.setColorAt(at, ink(k))
        p.setPen(QPen(ink(0.50), 1.2))
        p.setBrush(QBrush(disc))
        p.drawEllipse(QPointF(cx, cy), r, r)
        p.setBrush(Qt.BrushStyle.NoBrush)
        for rr, k in ((0.800, 0.20), (0.660, 0.14), (0.435, 0.24)):
            p.setPen(QPen(ink(k), 1))
            p.drawEllipse(QPointF(cx, cy), r * rr, r * rr)

        # Régua do aro
        major, minor = [], []
        for i in range(180):
            a = math.radians(i * 2)
            ca, sa = math.cos(a), math.sin(a)
            r0 = r * (0.945 if i % 15 == 0 else 0.965 if i % 5 == 0 else 0.978)
            (major if i % 15 == 0 else minor).append(
                QLineF(cx + ca * r0, cy + sa * r0, cx + ca * r * 0.992, cy + sa * r * 0.992))
        p.setPen(QPen(ink(0.32), 1))
        p.drawLines(minor)
        p.setPen(QPen(ink(0.85), 1.6))
        p.drawLines(major)

        # Trilhos dos medidores
        box = QRectF(cx - r * 0.885, cy - r * 0.885, r * 1.77, r * 1.77)
        p.setPen(QPen(ink(0.16), max(2.0, r * 0.022), cap=Qt.PenCapStyle.FlatCap))
        p.drawArc(box, 142 * 16, 76 * 16)
        p.drawArc(box, -38 * 16, 76 * 16)
        p.end()
        return pm

    def _sprite(self, col: QColor, radius: int, dpr: float) -> QPixmap:
        """Mancha de luz pronta. Uma por cor e tamanho em uso."""
        key = (col.rgb(), radius, dpr)
        pm = self._glow.get(key)
        if pm is None:
            if len(self._glow) >= 6:
                self._glow.clear()
            size = max(2, round(radius * 2 * dpr))
            pm = QPixmap(size, size)
            pm.setDevicePixelRatio(dpr)
            pm.fill(Qt.GlobalColor.transparent)
            g = QRadialGradient(radius, radius, radius)
            for at, a in ((0.0, 150), (0.25, 92), (0.55, 30), (1.0, 0)):
                c = QColor(col)
                c.setAlpha(a)
                g.setColorAt(at, c)
            q = QPainter(pm)
            q.fillRect(QRectF(0, 0, radius * 2, radius * 2), QBrush(g))
            q.end()
            self._glow[key] = pm
        return pm

    # ── quadro ────────────────────────────────────────────────────────────────

    def paint(
        self, p: QPainter, cx: float, cy: float, r: float,
        main: QColor, acc: QColor, bg: QColor,
        amp: float, speaking: bool, muted: bool, state: str,
        name: str = "", W: float = 0.0, H: float = 0.0,
    ) -> None:
        t, spin = self._t, self._spin
        amp = 0.0 if muted else min(1.0, max(0.0, amp))
        live = amp > 0.04
        busy = state in _BUSY and not muted
        # Só falar e pensar mudam a cor do núcleo. Ouvir já aparece no texto de
        # estado e nas barras; tingir tudo de verde a cada pausa cansava.
        hot = acc if (speaking or busy or muted) else _mix(main, QColor("#ffffff"), 0.55)
        base = _mix(bg, main, 0.09)  # o disco por baixo, para misturar as cores
        boot = self._stage("rings")

        def ink(col: QColor, k: float) -> QColor:
            return _mix(base, col, k)

        def stage(part: str) -> float:
            """Passa para a próxima parte. Na abertura ela entra por opacidade;
            depois disso é 1 e o desenho volta ao caminho opaco, o rápido."""
            k = self._stage(part)
            p.setOpacity(k)
            return k

        flat = Qt.PenCapStyle.FlatCap

        def ring(rr: float) -> QRectF:
            return QRectF(cx - r * rr, cy - r * rr, r * rr * 2, r * rr * 2)

        # 1. Brilho, no volume da voz
        halo = self._sprite(hot if (speaking or busy) else main,
                            max(8, int(r * 0.62)), p.device().devicePixelRatioF())
        p.setOpacity(boot * min(1.0, 0.45 + 0.12 * math.sin(t * 1.3) + 0.55 * amp))
        p.drawPixmap(QPointF(cx - int(r * 0.62), cy - int(r * 0.62)), halo)
        p.setOpacity(boot)
        p.setBrush(Qt.BrushStyle.NoBrush)

        # 2. Medidores
        for value, start, way in ((self._load[0], 218, -1), (self._load[1], -38, 1)):
            span = 76 * value * boot
            if span > 0.5:
                p.setPen(QPen(ink(main if value < 0.85 else QColor("#ff6b00"), 0.80),
                              max(2.0, r * 0.022), cap=flat))
                p.drawArc(ring(0.885), int(start * 16), int(way * span * 16))

        # 3. Anéis planos: blocos girando em sentidos opostos
        for rr, span, count, rate, col, k, wid in (
            (0.800, 40, 3, 7.0, main, 0.75, 0.020),
            (0.735, 100, 2, -13.0, hot, 0.62, 0.007),
            (0.660, 26, 4, 17.0, main, 0.42, 0.012),
        ):
            p.setPen(QPen(ink(col, k), max(1.2, r * wid), cap=flat))
            box = ring(rr)
            for i in range(count):
                p.drawArc(box, int((spin * rate + i * 360 / count) % 360 * 16),
                          int(span * boot * 16))
        # um ponto de luz com rastro, correndo no trilho externo
        head = spin * -46.0
        for i in range(6):
            p.setPen(QPen(ink(hot, 0.95 - i * 0.15), max(1.6, r * 0.010), cap=flat))
            p.drawArc(ring(0.930), int((head + i * 5) % 360 * 16), 5 * 16)

        a = self._ticks + spin * 0.10
        dirs = np.stack([np.cos(a), np.sin(a)], 1) * r
        self._lines(p, QPen(ink(main, 0.34), 1), cx, cy, dirs * 0.690, dirs * 0.715)

        boot = stage("gyro")
        # 4. Giroscópio: três círculos em 3D, a metade da frente mais clara
        for i, (rr, wid) in enumerate(((0.600, 1.8), (0.555, 1.3), (0.510, 1.3))):
            rot = _rotation(1.05 + i * 0.9 + spin * (0.21, -0.16, 0.12)[i],
                            0.4 + i * 1.3 + spin * (0.13, 0.24, -0.19)[i], i * 0.7)
            u, v = rot[:, 0], rot[:, 1]
            front = -math.atan2(u[2], v[2])
            for half, k in ((math.pi, 0.22), (0.0, 0.85 if i == 0 else 0.60)):
                th = np.linspace(front + half, front + half + math.pi, 30)
                xy = (np.outer(np.cos(th), u) + np.outer(np.sin(th), v))[:, :2] * r * rr * boot
                p.setPen(QPen(ink(hot if i == 1 else main, k), wid))
                p.drawPolyline(QPolygonF([QPointF(cx + x, cy + y) for x, y in xy.tolist()]))
            # uma marca presa ao anel, que é o que faz o olho ler a rotação
            th = spin * (0.9 + 0.3 * i)
            q = (u * math.cos(th) + v * math.sin(th)) * r * rr * boot
            p.setPen(QPen(ink(hot, 0.95 if q[2] > 0 else 0.35),
                          max(3.0, r * 0.018), cap=Qt.PenCapStyle.RoundCap))
            p.drawPoint(QPointF(cx + q[0], cy + q[1]))

        # 5. A voz, em barras
        stage("bars")
        wave = 0.5 + 0.5 * np.sin(t * 5.0 + self._bar_phase)
        idle = 0.010 + 0.006 * np.sin(t * 1.4 + self._bar_phase)
        size = (idle + amp * 0.115 * (0.25 + 0.75 * wave))[:, None]
        at = self._bars * r
        self._lines(p, QPen(ink(hot if live else main, 0.45 + 0.5 * amp),
                            max(1.6, r * 0.009), cap=flat),
                    cx, cy, at * 0.350, at * (0.350 + size))

        # 6. A malha
        boot = stage("mesh")
        pts = self._points
        push = 1.0 + 0.025 * np.sin(t * 1.1 + pts[:, 1] * 3.0)
        if live:
            push = push + amp * 0.17 * np.sin(pts[:, 0] * 5.0 + t * 9.0) * np.cos(
                pts[:, 1] * 4.0 - t * 7.0)
        xyz = (pts * push[:, None]) @ _rotation(0.42, spin * 0.30, 0.18).T
        depth = xyz[:, 2]
        xy = xyz[:, :2] * (r * 0.300 * boot)
        e = self._edges
        level = np.clip(((depth[e[:, 0]] + depth[e[:, 1]]) * 0.75 + 1.5), 0, 2.99).astype(int)
        for k, shade in ((0, 0.16), (1, 0.34), (2, 0.72)):
            pick = e[level == k]
            if len(pick):
                self._lines(p, QPen(ink(hot if k == 2 else main, shade), 1),
                            cx, cy, xy[pick[:, 0]], xy[pick[:, 1]])
        p.setPen(QPen(ink(hot, 0.95), max(2.0, r * 0.011), cap=Qt.PenCapStyle.RoundCap))
        p.drawPoints(QPolygonF([QPointF(cx + x, cy + y) for x, y in xy[depth > 0.25].tolist()]))

        # 7. Onda ao trocar de estado
        stage("name")
        if self._pulse > 0.02:
            rr = 0.36 + (1.0 - self._pulse) * 0.62
            p.setPen(QPen(ink(hot, self._pulse * 0.8), max(1.5, r * 0.010)))
            p.drawEllipse(QPointF(cx, cy), r * rr, r * rr)

        # 8. Textos
        small = max(7, int(r * 0.030))
        if r > 150:
            p.setFont(QFont(self.font_family, small, QFont.Weight.Bold))
            for label, value, side in (("CPU", self._load[0], -1), ("MEM", self._load[1], 1)):
                p.setPen(ink(main, 0.85))
                x = cx + side * r * 0.82 - r * 0.20
                p.drawText(QRectF(x, cy + r * 0.80, r * 0.40, small * 2.2),
                           Qt.AlignmentFlag.AlignCenter, f"{label} {value * 100:.0f}%")
        if name:
            space = max(1.0, r * 0.016)
            fsz = max(8, int(min(r * 0.085, r * 0.62 / len(name) * 1.15 - space)))
            f = QFont(self.font_family, fsz, QFont.Weight.Bold)
            f.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, space)
            p.setFont(f)
            box = QRectF(cx - r + space / 2, cy - fsz, r * 2, fsz * 2)
            dark = _mix(bg, base, 0.4)
            p.setPen(dark)
            for ox, oy in ((-2, 0), (2, 0), (0, -2), (0, 2)):
                p.drawText(box.translated(ox, oy), Qt.AlignmentFlag.AlignCenter, name)
            p.setPen(ink(QColor("#ffffff"), 0.92))
            p.drawText(box, Qt.AlignmentFlag.AlignCenter, name)
        p.setOpacity(1.0)

    @staticmethod
    def _lines(p: QPainter, pen: QPen, cx: float, cy: float, a, b) -> None:
        both = np.concatenate([a, b], 1)
        both[:, (0, 2)] += cx
        both[:, (1, 3)] += cy
        p.setPen(pen)
        p.drawLines([QLineF(*row) for row in both.tolist()])
