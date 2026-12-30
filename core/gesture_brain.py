"""
core/gesture_brain.py — de 21 pontos da mão para o que o computador deve fazer.

Só contas: não abre câmera, não mexe no mouse e não sabe que horas são (o tempo
entra em cada quadro). Por isso dá para testar tudo sem webcam. Quem chama é
core/gesture_worker.py, quem obedece é core/pointer.py.

OS SINAIS
    palma aberta parada ... assume o controle
    mão aberta ou apontando move o cursor
    polegar + indicador ... clica; segurando, arrasta
    polegar + médio ....... botão direito
    dois dedos ............ rola (quanto mais longe de onde começou, mais rápido)
    três dedos ............ cima: janelas abertas; baixo: área de trabalho;
                            lado: volta à janela anterior
    duas palmas ........... afastar e aproximar: zoom
    hang loose ............ subir e descer: volume
    joinha ................ toca e pausa
    chifrinho ............. roda a rotina escolhida nas configurações
    punho ................. solta o controle

DE ONDE VÊM OS NÚMEROS
    De mãos de verdade: as 4.787 anotadas do projeto hand-gesture-recognition-
    mediapipe (Apache 2.0) e as fotos de teste do MediaPipe. Com eles, 98% das
    pinças são reconhecidas. Tudo é medido em "palmas" (do pulso à base do dedo
    médio), então vale igual de perto e de longe.

CONTRA CLIQUE FALSO
    * Um punho se fechando passa por perto de uma pinça. Só vale pinça de uma mão
      que estava aberta um instante antes, com os outros dedos soltos, e por dois
      quadros seguidos. Fechando 372 punhos de verdade, isso baixou os cliques sem
      querer de até 11% para 2%, e os que sobram são mãos meio abertas.
    * Ao fechar a pinça a mão se mexe um pouco. O clique vai para onde o cursor
      estava antes disso, e o cursor fica preso ali até a mão andar de verdade.
    * Todo sinal que não é clique precisa durar um pouco para valer.
"""

from __future__ import annotations

import math
from collections import deque

EXTENDED = 1.10      # ponta mais longe do pulso que a junta: dedo esticado
LOOSE = 1.00         # nem esticado nem fechado
PINCH_ON, PINCH_OFF = 0.26, 0.42
RIGHT_ON, RIGHT_OFF = 0.20, 0.38

ENGAGE_S = 0.45      # palma parada para assumir
LOST_S = 0.45        # sem ver a mão: solta tudo
FIST_S = 0.45        # punho para soltar
SETTLE_S = 0.10      # um sinal precisa durar isto para trocar de modo
MOUSE_WINS_S = 1.2   # depois que alguém mexe no mouse de verdade
SENSITIVITY = {"baixa": 4.4, "média": 3.4, "alta": 2.6}  # palmas para atravessar a tela

_NAMES = {
    (1, 1, 1, 1): "open", (1, 0, 0, 0): "point", (1, 1, 0, 0): "two",
    (1, 1, 1, 0): "three", (1, 0, 0, 1): "rock", (0, 0, 0, 1): "shaka",
    (0, 0, 0, 0): "fist",
}
_MODES = {"two": "scroll", "three": "swipe", "shaka": "volume", "thumb": "play",
          "rock": "routine", "fist": "fist"}


def _d(a, b) -> float:
    return math.hypot(a[0] - b[0], a[1] - b[1])


class Hand:
    """O que se tira dos pontos de UMA mão num quadro.

    `points`: 21 pares (x, y), x já espelhado (direita da pessoa = maior), os dois
    em alturas de imagem. `side`: "Right" ou "Left", a mão da pessoa."""

    def __init__(self, points, side: str = "Right", mirrored: bool = True):
        self.points = p = points
        self.side = side
        wrist = p[0]
        # De lado a palma encurta num sentido, e inclinada, no outro: vale o maior.
        self.size = max(_d(p[9], wrist), 1.25 * _d(p[5], p[17]), 1e-6)
        self.fingers = [_d(p[tip], wrist) / max(_d(p[knee], wrist), 1e-6)
                        for knee, tip in ((6, 8), (10, 12), (14, 16), (18, 20))]
        self.pinch = _d(p[4], p[8]) / self.size
        self.right_pinch = _d(p[4], p[12]) / self.size
        # A base dos quatro dedos: mexe pouco quando a pinça fecha.
        self.x = sum(p[i][0] for i in (5, 9, 13, 17)) / 4
        self.y = sum(p[i][1] for i in (5, 9, 13, 17)) / 4
        u, w = (p[5][0] - wrist[0], p[5][1] - wrist[1]), (p[17][0] - wrist[0], p[17][1] - wrist[1])
        turn = (u[0] * w[1] - u[1] * w[0]) * (1 if side == "Right" else -1)
        self.palm_to_camera = (turn > 0) == mirrored
        self.upright = p[9][1] < wrist[1] - 0.5 * _d(p[9], wrist)
        self.pose = self._pose()

    def _pose(self) -> str:
        p, f = self.points, self.fingers
        name = _NAMES.get(tuple(int(v > EXTENDED) for v in f), "")
        thumb_out = _d(p[4], p[17]) / max(_d(p[5], p[17]), 1e-6)
        if name == "shaka" and thumb_out < 1.5:
            return ""
        if name == "fist":
            others = min(p[i][1] for i in range(21) if i not in (2, 3, 4))
            if p[4][1] < others - 0.25 * self.size:
                return "thumb"  # a ponta do polegar é, com folga, o ponto mais alto
        return name

    @property
    def can_pinch(self) -> bool:
        """Indicador não enrolado e os outros soltos. Num punho, não."""
        return self.fingers[0] > 0.82 and sum(v > LOOSE for v in self.fingers[1:]) >= 2

    @property
    def can_right_pinch(self) -> bool:
        return (self.fingers[1] > 0.82 and self.fingers[0] > 1.05 and self.pinch > 0.3
                and max(self.fingers[2:]) > LOOSE)

    @property
    def is_greeting(self) -> bool:
        """Palma aberta, de pé, virada para a câmera. Quem digita não faz isto."""
        thumb = _d(self.points[4], self.points[17]) / max(_d(self.points[5], self.points[17]), 1e-6)
        return (self.pose == "open" and self.palm_to_camera and self.upright and thumb > 1.25
                and 0.07 < self.size < 0.6)


class OneEuro:
    """Filtro que segura o tremor quando a mão está parada e quase não atrasa quando
    ela anda (Casiez, Roussel e Vogel, CHI 2012)."""

    def __init__(self, cutoff: float = 1.1, beta: float = 9.0):
        self.cutoff, self.beta = cutoff, beta
        self.value = self.speed = 0.0
        self.at: float | None = None

    @staticmethod
    def _alpha(cutoff: float, dt: float) -> float:
        r = 2 * math.pi * cutoff * dt
        return r / (r + 1)

    def reset(self) -> None:
        self.at = None

    def __call__(self, value: float, t: float) -> float:
        if self.at is None or t <= self.at:
            if self.at is None:
                self.value, self.speed, self.at = value, 0.0, t
            return self.value
        dt, self.at = t - self.at, t
        self.speed += self._alpha(1.0, dt) * ((value - self.value) / dt - self.speed)
        self.value += self._alpha(self.cutoff + self.beta * abs(self.speed), dt) * (
            value - self.value)
        return self.value


class Brain:
    """Chame step() a cada quadro. Devolve uma lista de ações, na ordem:

    ("move", u, v)      cursor, de 0 a 1 na área controlada
    ("down",) ("up",)   botão esquerdo
    ("right",)          clique direito
    ("scroll", n) ("hscroll", n) ("zoom", n) ("volume", n)   em passos
    ("key", nome)       "tasks", "desktop", "switch", "play"
    ("routine",)        o chifrinho
    ("engaged",) ("released", motivo)
    """

    def __init__(self, aspect: float = 4 / 3, screen: float = 16 / 9,
                 sensitivity: str = "média", hand: str = "qualquer"):
        self.aspect, self.screen = aspect, screen
        self.sensitivity = SENSITIVITY.get(sensitivity, SENSITIVITY["média"])
        self.wanted = {"direita": "Right", "esquerda": "Left"}.get(hand, "")
        self.engaged = False
        self.mode = "idle"
        self.progress = 0.0      # quanto falta para assumir, ou para a pinça fechar
        self.cursor = (0.5, 0.5)
        self.hand: Hand | None = None
        self._fx, self._fy = OneEuro(), OneEuro()
        self._reset()
        self._blocked = 0.0

    def _reset(self) -> None:
        self._seen = -9.0
        self._greet_at: float | None = None
        self._greet_xy = (0.0, 0.0)
        self._pose, self._pose_at = "", 0.0
        self._pressed = self._dragging = False
        self._right = self._almost = False
        self._right_at: float | None = None
        self._open_at = self._middle_at = -9.0
        self._trail: deque = deque(maxlen=30)   # (t, cursor)
        self._path: deque = deque(maxlen=30)    # (t, x, y) da mão
        self._size = 0.17                       # e o tamanho dela
        self._mark = (0.0, 0.0)                 # onde o gesto começou
        self._done = False                      # o gesto de uma vez só já valeu
        self._rate_at: float | None = None
        self._carry = 0.0
        self._cool = 0.0
        self._zoom_from: float | None = None
        self._zoom_at: float | None = None
        self._zone: tuple[float, float, float, float] | None = None
        self._hold_until = 0.0
        self._last_click = (-9.0, (0.0, 0.0))
        self._fx.reset()
        self._fy.reset()

    # ── o que quem chama precisa saber ───────────────────────────────────────

    @property
    def greeting(self) -> bool:
        """Uma palma está esperando para assumir."""
        return not self.engaged and self._greet_at is not None

    @property
    def wants_two(self) -> bool:
        return self.mode == "zoom" or self._zoom_from is not None

    @property
    def could_be_two(self) -> bool:
        """Vale procurar a segunda mão: esta aqui está aberta e sem fazer nada."""
        return self.mode == "move" and self.hand is not None and self.hand.pose == "open"

    # ── entrada ──────────────────────────────────────────────────────────────

    def mouse_moved(self, t: float) -> list[tuple]:
        """Alguém pegou no mouse de verdade. Ele manda."""
        self._blocked = t + MOUSE_WINS_S
        return self.release("mouse")

    def step(self, t: float, hands: list[Hand], cursor: tuple[float, float] = (0.5, 0.5)
             ) -> list[tuple]:
        """`cursor`: onde ele está agora, usado só na hora de assumir."""
        hand = self._choose(hands)
        self.hand = hand
        if hand is None:
            self.progress = 0.0
            self._greet_at = None
            if self.engaged and t - self._seen > LOST_S:
                return self.release("sem mão")
            return []
        self._seen = t
        if not self.engaged:
            return self._greet(t, hand, cursor)
        self._path.append((t, hand.x, hand.y))
        self._size = hand.size
        if hand.pinch > 0.42 and hand.fingers[0] > LOOSE:
            self._open_at = t
        if hand.fingers[1] > 1.05 and hand.right_pinch > 0.4:
            self._middle_at = t

        both = self._both_open(hands)
        if self.mode == "zoom" or (both and self.mode == "move" and not self._pressed):
            out = self._zoom(t, both)
            if out is not None:
                return out
        if self._pressed or self.mode == "move":
            out = self._pinches(t, hand)
            if out is not None:
                return out
        return self._pose_mode(t, hand)

    def _choose(self, hands: list[Hand]) -> Hand | None:
        """A mão da pessoa que manda. Uma vez no controle, é a mais perto de onde ela
        estava: outra que apareça no quadro não toma o cursor."""
        if self.engaged and self._path:
            _, x, y = self._path[-1]
            near = [h for h in hands if math.hypot(h.x - x, h.y - y) < 1.6 * self._size]
            return min(near, key=lambda h: math.hypot(h.x - x, h.y - y), default=None)
        fit = [h for h in hands if not self.wanted or h.side == self.wanted]
        greeting = [h for h in fit if h.is_greeting]
        return max(greeting or fit, key=lambda h: h.size, default=None)

    # ── assumir e soltar ─────────────────────────────────────────────────────

    def _greet(self, t: float, hand: Hand, cursor) -> list[tuple]:
        still = (self._greet_at is not None and
                 math.hypot(hand.x - self._greet_xy[0], hand.y - self._greet_xy[1])
                 < 0.45 * hand.size)
        if t < self._blocked or not hand.is_greeting:
            self._greet_at, self.progress = None, 0.0
            return []
        if not still:
            self._greet_at, self._greet_xy = t, (hand.x, hand.y)
        self.progress = min(1.0, (t - self._greet_at) / ENGAGE_S)
        if self.progress < 1.0:
            return []
        self._reset()
        self._seen = t
        self.engaged, self.mode, self.progress = True, "move", 0.0
        self.cursor = cursor
        self._path.append((t, hand.x, hand.y))
        self._size = hand.size
        self._anchor(hand)
        return [("engaged",)]

    def release(self, why: str) -> list[tuple]:
        out = [("up",)] if self._pressed else []
        if self.engaged:
            out.append(("released", why))
        self.engaged, self.mode, self.progress = False, "idle", 0.0
        self._reset()
        return out

    # ── cursor ───────────────────────────────────────────────────────────────

    def _anchor(self, hand: Hand) -> None:
        """Põe a área de movimento de um jeito que a mão, onde está, seja o cursor,
        onde está. A área cabe sempre na imagem: dá para chegar aos quatro cantos."""
        s = hand.size
        left, right = 0.45 * s, self.aspect - 0.45 * s
        top, bottom = 1.05 * s, 1 - 0.95 * s   # dedos em cima, pulso embaixo
        width = min(self.sensitivity * s, max(0.2, right - left))
        height = min(width / self.screen, max(0.12, bottom - top))
        u, v = self.cursor
        x = min(max(hand.x - u * width, left), max(left, right - width))
        y = min(max(hand.y - v * height, top), max(top, bottom - height))
        self._zone = (x, y, width, height)
        self._fx.reset()
        self._fy.reset()

    def _mapped(self, hand: Hand) -> tuple[float, float]:
        x, y, width, height = self._zone
        return (hand.x - x) / width, (hand.y - y) / height

    def _move(self, t: float, hand: Hand) -> list[tuple]:
        u, v = self._mapped(hand)
        u, v = self._fx(u, t), self._fy(v, t)
        self._trail.append((t, self.cursor))
        if t < self._hold_until:
            return []
        self.cursor = (min(1.0, max(0.0, u)), min(1.0, max(0.0, v)))
        return [("move", *self.cursor)]

    def _aimed(self, t: float) -> tuple[float, float]:
        """Onde o cursor estava antes de a pinça começar a mexer a mão."""
        for at, where in reversed(self._trail):
            if t - at >= 0.10:
                return where
        return self.cursor

    # ── pinças ───────────────────────────────────────────────────────────────

    def _pinches(self, t: float, hand: Hand) -> list[tuple] | None:
        """None: não há pinça, siga com os outros sinais."""
        self.progress = min(1.0, max(0.0, (0.75 - hand.pinch) / (0.75 - PINCH_ON)))
        if self._pressed:
            if hand.pinch > PINCH_OFF:
                self._pressed = self._dragging = False
                self.mode = "move"
                self._hold_until = t + 0.12  # os dedos abrindo também mexem a mão
                self._anchor(hand)
                return [("up",)]
            return self._drag(t, hand)
        if (hand.pinch < PINCH_ON and hand.can_pinch and t - self._open_at < 0.6
                and not self._right):
            # Um quadro só pode ser erro do rastreador, a não ser que os dedos já
            # estejam encostados.
            if not self._almost and hand.pinch > 0.15:
                self._almost = True
                return []
            where = self._aimed(t)
            last, spot = self._last_click
            if t - last < 0.6 and math.hypot(where[0] - spot[0], where[1] - spot[1]) < 0.03:
                where = spot  # duplo clique: os dois no mesmo ponto
            self._last_click = (t, where)
            self.cursor = where
            self._pressed, self.mode = True, "pinch"
            self._mark = (hand.x, hand.y)
            return [("move", *where), ("down",)]
        self._almost = False

        if self._right:
            if hand.right_pinch > RIGHT_OFF:
                self._right, self._right_at = False, None
                self._hold_until = t + 0.12
                self._anchor(hand)
            return []
        if hand.right_pinch < RIGHT_ON and hand.can_right_pinch and t - self._middle_at < 0.6:
            if self._right_at is None:
                self._right_at = t
            if t - self._right_at >= 0.06:
                self._right = True
                self.cursor = self._aimed(self._right_at)
                return [("move", *self.cursor), ("right",)]
            return []
        self._right_at = None
        return None

    def _drag(self, t: float, hand: Hand) -> list[tuple]:
        if not self._dragging:
            if math.hypot(hand.x - self._mark[0], hand.y - self._mark[1]) < 0.20 * hand.size:
                return []
            self._dragging, self.mode = True, "drag"
            self._anchor(hand)  # a partir daqui, sem descontar o que já andou
        return self._move(t, hand)

    # ── duas mãos ────────────────────────────────────────────────────────────

    @staticmethod
    def _both_open(hands: list[Hand]) -> float:
        """Distância entre as duas palmas abertas, em palmas; 0 se não há duas."""
        flat = sorted((h for h in hands if h.pose == "open" and h.upright),
                      key=lambda h: -h.size)[:2]
        if len(flat) < 2 or flat[1].size < 0.5 * flat[0].size:
            return 0.0
        a, b = flat
        return math.hypot(a.x - b.x, a.y - b.y) / ((a.size + b.size) / 2)

    def _zoom(self, t: float, apart: float) -> list[tuple] | None:
        if not apart:
            if self.mode == "zoom" and self._zoom_at is not None and t - self._zoom_at < 0.3:
                return []  # um quadro ruim não acaba com o gesto
            self._zoom_from = self._zoom_at = None
            if self.mode == "zoom":
                self.mode = "move"
                self._anchor(self.hand)
            return None
        self._zoom_at = t
        if self._zoom_from is None:
            self._zoom_from, self._rate_at = apart, t
            return []
        if self.mode != "zoom":
            if t - self._rate_at < 0.2:
                return []
            self.mode, self._zoom_from = "zoom", apart
            return []
        steps = int(math.log(max(apart, 0.1) / self._zoom_from) / math.log(1.13))
        if not steps:
            return []
        self._zoom_from *= 1.13 ** steps
        return [("zoom", max(-3, min(3, steps)))]

    # ── os outros sinais ─────────────────────────────────────────────────────

    def _pose_mode(self, t: float, hand: Hand) -> list[tuple]:
        if hand.pose != self._pose:
            self._pose, self._pose_at = hand.pose, t
        lasted = t - self._pose_at
        wanted = _MODES.get(hand.pose, "move")
        if wanted != self.mode and lasted >= SETTLE_S:
            self.mode = wanted
            self._mark = (hand.x, hand.y)
            self._done, self._rate_at, self._carry = False, t, 0.0
            if wanted == "move":
                self._anchor(hand)
        if self.mode == "move":
            # Um sinal começando já segura o cursor: formar "dois dedos" não arrasta.
            return self._move(t, hand) if wanted == "move" else []
        if wanted != self.mode:
            return []
        self.progress = 0.0
        return getattr(self, f"_{self.mode}")(t, hand, lasted)

    def _scroll(self, t, hand, lasted) -> list[tuple]:
        dx = (hand.x - self._mark[0]) / hand.size
        dy = (hand.y - self._mark[1]) / hand.size
        side = abs(dx) > 1.6 * abs(dy)
        away = dx if side else -dy
        force = max(0.0, abs(away) - 0.18)
        dt, self._rate_at = min(0.1, t - self._rate_at), t
        if not force:
            self._carry = 0.0
            return []
        self._carry += math.copysign(min(28.0, 3 + 22 * force ** 1.4), away) * dt
        steps = int(self._carry)
        self._carry -= steps
        return [("hscroll" if side else "scroll", steps)] if steps else []

    def _swipe(self, t, hand, lasted) -> list[tuple]:
        if t < self._cool:
            return []
        start = next(((x, y) for at, x, y in self._path if t - at <= 0.35 and at >= self._pose_at),
                     (hand.x, hand.y))
        dx, dy = (hand.x - start[0]) / hand.size, (hand.y - start[1]) / hand.size
        if max(abs(dx), abs(dy)) < 0.75:
            return []
        self._cool = t + 0.9
        if abs(dx) > abs(dy):
            return [("key", "switch")]
        return [("key", "tasks" if dy < 0 else "desktop")]

    def _volume(self, t, hand, lasted) -> list[tuple]:
        steps = int((self._mark[1] - hand.y) / (0.14 * hand.size))
        if not steps:
            return []
        self._mark = (hand.x, self._mark[1] - steps * 0.14 * hand.size)
        return [("volume", max(-5, min(5, steps)))]

    def _once(self, lasted: float, wait: float, action: tuple) -> list[tuple]:
        self.progress = 0.0 if self._done else min(1.0, lasted / wait)
        if self._done or lasted < wait:
            return []
        self._done = True
        return [action]

    def _play(self, t, hand, lasted) -> list[tuple]:
        return self._once(lasted, 0.6, ("key", "play"))

    def _routine(self, t, hand, lasted) -> list[tuple]:
        return self._once(lasted, 0.9, ("routine",))

    def _fist(self, t, hand, lasted) -> list[tuple]:
        self.progress = min(1.0, lasted / FIST_S)
        return self.release("punho") if lasted >= FIST_S else []
