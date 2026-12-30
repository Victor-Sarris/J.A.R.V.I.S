"""
Moldes de mão para os testes de gestos: os 21 pontos, em centésimos de palma, a partir
da base dos dedos.

Vêm de mãos de verdade, vistas pelo rastreador: fotos de teste do MediaPipe e o projeto
hand-gesture-recognition-mediapipe (os dois Apache 2.0). "three" e "right" não tinham
foto: são a "two" com o anelar esticado e a "open" com o polegar no médio.
"""

import math
import random

from core.gesture_brain import Brain, Hand

SHAPES = {
    # palma aberta
    "open": [
        (-58, 71), (-71, 34), (-75, -5), (-76, -38), (-79, -62), (-25, -24), (-8, -60), (2,
        -82), (10, -99), (-3, -13), (25, -47), (40, -68), (51, -83), (10, 6), (42, -19),
        (59, -35), (72, -47), (17, 30), (47, 22), (65, 16), (78, 9)],
    # só o indicador
    "point": [
        (13, 92), (-17, 72), (-37, 36), (-35, 5), (-25, -17), (-36, -9), (-51, -60), (-57,
        -90), (-59, -114), (-11, -5), (-10, -35), (-8, -1), (-7, 24), (13, 2), (16, -29),
        (11, 3), (7, 26), (34, 12), (33, -7), (24, 11), (19, 28)],
    # dois dedos
    "two": [
        (-7, 73), (-38, 74), (-50, 66), (-29, 67), (-6, 65), (-42, -6), (-61, -56), (-70,
        -88), (-75, -117), (-9, -11), (6, -65), (18, -99), (29, -130), (17, -1), (35, -9),
        (28, 30), (19, 55), (34, 18), (47, 20), (39, 49), (30, 70)],
    # três dedos
    "three": [
        (-7, 73), (-38, 74), (-50, 66), (-29, 67), (-6, 65), (-42, -6), (-61, -56), (-70,
        -88), (-75, -117), (-9, -11), (6, -65), (18, -99), (29, -130), (17, -1), (31, -46),
        (42, -79), (51, -108), (34, 18), (47, 20), (39, 49), (30, 70)],
    # chifrinho
    "rock": [
        (26, 89), (-23, 69), (-47, 34), (-47, -5), (-21, -19), (-39, 5), (-47, -33), (-53,
        -59), (-55, -78), (-14, -2), (-19, -39), (-20, -23), (-17, -2), (12, -3), (9, -36),
        (3, -20), (3, 1), (41, 0), (45, -35), (46, -54), (47, -68)],
    # hang loose
    "shaka": [
        (91, 23), (70, -8), (40, -27), (19, -43), (11, -61), (1, -27), (-26, 8), (-12, 24),
        (6, 30), (-3, -12), (-23, 26), (-5, 40), (13, 46), (-2, 8), (-24, 40), (-6, 53),
        (13, 59), (3, 31), (-34, 43), (-56, 50), (-75, 54)],
    # joinha
    "thumb": [
        (75, 53), (82, 9), (72, -30), (55, -61), (54, -87), (16, -34), (7, -17), (20, -3),
        (33, 2), (0, -13), (0, 3), (16, 13), (29, 17), (-7, 11), (-4, 21), (10, 30), (23,
        33), (-9, 36), (-8, 42), (4, 48), (16, 50)],
    # punho
    "fist": [
        (41, 79), (11, 87), (-24, 74), (-29, 51), (-13, 25), (-39, 12), (-58, -17), (-44,
        -17), (-28, -3), (-14, -3), (-24, -43), (-7, -32), (5, -10), (13, -7), (13, -39),
        (24, -21), (28, 2), (40, -2), (45, -23), (50, -10), (49, 9)],
    # polegar com indicador
    "ok": [
        (23, 93), (-25, 84), (-57, 69), (-82, 54), (-93, 29), (-28, 14), (-60, -8), (-80,
        2), (-87, 21), (-9, -2), (-29, -41), (-48, -64), (-65, -81), (10, -7), (3, -48),
        (-7, -73), (-18, -93), (27, -6), (29, -39), (25, -63), (18, -83)],
    # polegar com médio
    "right": [
        (-58, 71), (-70, 34), (-74, -5), (-41, -27), (-8, -50), (-25, -24), (-8, -60), (2,
        -81), (10, -98), (-3, -13), (25, -47), (3, -63), (-11, -54), (10, 6), (42, -19),
        (59, -35), (72, -47), (17, 30), (47, 22), (65, 16), (78, 9)],
    # punho que passa por uma pinça enquanto fecha
    "tight": [
        (-2, 36), (-27, 11), (-48, -7), (-65, -13), (-81, -9), (-20, -34), (-53, -16), (-65,
        -2), (-71, 2), (0, -16), (-47, 15), (-52, 24), (-48, 21), (8, 11), (-36, 38), (-34,
        39), (-24, 33), (12, 39), (-23, 55), (-21, 52), (-11, 44)],
}
FPS = 30


def shape(name, other=None, k=0.0):
    """Um molde, ou o caminho entre dois."""
    a, b = SHAPES[name], SHAPES[other or name]
    return [(x + (u - x) * k, y + (v - y) * k) for (x, y), (u, v) in zip(a, b)]


def hand(points, at=(0.66, 0.5), size=0.17, side="Right", noise=0.0, rng=random):
    """`at` e `size` em alturas de imagem, já espelhado, como o Brain recebe."""
    flip = -1 if side == "Left" else 1
    return Hand([(at[0] + flip * x * size / 100 + rng.gauss(0, noise),
                  at[1] + y * size / 100 + rng.gauss(0, noise)) for x, y in points], side)


class Person:
    """Alguém na frente da câmera. Guarda tudo o que o Brain mandou fazer."""

    def __init__(self, noise=0.0008, size=0.17, side="Right", **options):
        self.brain = Brain(**options)
        self.t, self.at, self.pose = 0.0, (0.66, 0.5), "open"
        self.noise, self.size, self.side = noise, size, side
        self.others = []           # outras mãos no quadro
        self.did = []
        self.rng = random.Random(7)

    def frame(self, points):
        hands = [hand(points, self.at, self.size, self.side, self.noise, self.rng)
                 ] if points else []
        self.t += 1 / FPS
        self.did += self.brain.step(self.t, hands + self.others, (0.5, 0.5))

    def hold(self, pose, seconds):
        """Fica num sinal. None: sem mão."""
        self.pose = pose or self.pose
        for _ in range(round(seconds * FPS)):
            self.frame(shape(pose) if pose else None)
        return self

    def go(self, dx, dy, seconds):
        """Anda com a mão, em palmas, no sinal em que está."""
        x, y = self.at
        n = max(1, round(seconds * FPS))
        for i in range(1, n + 1):
            k = (1 - math.cos(math.pi * i / n)) / 2
            self.at = (x + dx * self.size * k, y + dy * self.size * k)
            self.frame(shape(self.pose))
        return self

    def turn(self, pose, seconds=0.13):
        """Passa de um sinal para outro, como uma mão passa."""
        n = max(1, round(seconds * FPS))
        for i in range(1, n + 1):
            self.frame(shape(self.pose, pose, i / n))
        self.pose = pose
        return self

    def take(self):
        """Mostra a palma e assume o controle."""
        self.hold("open", 0.7)
        assert self.brain.engaged
        self.did.clear()
        return self

    def names(self):
        return [a[0] for a in self.did if a[0] != "move"]
