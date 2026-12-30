"""Controle por gestos: o que cada sinal faz, e o que nunca pode acontecer."""

import collections
import ctypes
import json
import math
import os
import random
import subprocess
import sys
import threading
import time
import types
import zipfile

import pytest

from core import confirm, gesture_worker, gestures, history, pointer, toolbox
from core.gesture_brain import Brain
from maos import SHAPES, Person, hand, shape

# ── reconhecer ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("name", ["open", "point", "two", "three", "rock", "shaka", "thumb",
                                  "fist"])
@pytest.mark.parametrize("size", [0.08, 0.17, 0.32])
@pytest.mark.parametrize("side", ["Right", "Left"])
def test_sinais_de_perto_de_longe_e_das_duas_maos(name, size, side):
    assert hand(SHAPES[name], size=size, side=side).pose == name


def test_so_a_palma_de_frente_assume():
    assert hand(SHAPES["open"]).is_greeting
    back = hand([(-x, y) for x, y in SHAPES["open"]])  # as costas da mesma mão
    down = hand([(x, -y) for x, y in SHAPES["open"]])  # dedos para baixo, no teclado
    assert back.pose == down.pose == "open" and not back.is_greeting and not down.is_greeting


# ── assumir e soltar ──────────────────────────────────────────────────────────


def test_assume_com_a_palma_parada_e_nao_pula():
    p = Person().hold("open", 0.3)
    assert not p.brain.engaged and 0.4 < p.brain.progress < 1
    p.hold("open", 0.4)
    assert p.names() == ["engaged"] and p.brain.cursor == pytest.approx((0.5, 0.5), abs=0.01)


@pytest.mark.parametrize("pose", ["point", "fist", "two", "ok", "thumb"])
def test_outros_sinais_nao_assumem(pose):
    assert not Person().hold(pose, 2).did


def test_mao_passando_nao_assume():
    p = Person()
    for _ in range(4):
        p.go(2.5, 0, 0.4).go(-2.5, 0, 0.4)
    assert p.did == []


def test_punho_solta_e_nao_clica():
    p = Person().take().turn("fist").hold("fist", 0.6)
    assert p.did[-1] == ("released", "punho") and "down" not in p.names()


@pytest.mark.parametrize("fist", ["fist", "tight"])
@pytest.mark.parametrize("seconds", [0.03, 0.1, 0.2, 0.4])
def test_fechar_a_mao_em_qualquer_velocidade_nao_clica(seconds, fist):
    p = Person().take()
    for _ in range(5):
        p.turn(fist, seconds).hold(fist, 0.2).turn("open", seconds).hold("open", 0.2)
    assert "down" not in p.names() and "right" not in p.names()


def test_mao_que_some_no_meio_do_arrasto_solta_o_botao():
    p = Person().take().turn("ok").go(1, 0, 0.4)
    p.hold(None, 0.2)
    assert p.brain.engaged  # um piscar da câmera não derruba
    p.hold(None, 0.4)
    assert p.names() == ["down", "up", "released"]


def test_mouse_de_verdade_manda():
    p = Person().take().turn("ok")
    assert p.brain.mouse_moved(p.t) == [("up",), ("released", "mouse")]
    p.did.clear()
    p.hold("open", 1.0)
    assert not p.brain.engaged
    p.hold("open", 1.0)
    assert p.brain.engaged


def test_outra_mao_no_quadro_nao_toma_o_cursor():
    p = Person().take()
    p.others = [hand(SHAPES["point"], at=(0.2, 0.4), size=0.3)]
    p.hold("open", 0.5).hold(None, 0.3)
    x, y = p.brain.cursor
    assert abs(x - 0.5) < 0.02 and abs(y - 0.5) < 0.02


def test_so_a_mao_escolhida():
    assert not Person(side="Left", hand="direita").hold("open", 1).did
    assert Person(side="Left", hand="esquerda").hold("open", 1).names() == ["engaged"]


# ── cursor ────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("size", [0.08, 0.17, 0.28])
@pytest.mark.parametrize("sensitivity", ["baixa", "média", "alta"])
def test_alcanca_os_quatro_cantos(size, sensitivity):
    for sx, sy in ((1, 1), (-1, 1), (1, -1), (-1, -1)):
        p = Person(size=size, sensitivity=sensitivity).take()
        x = 1.333 - 0.45 * size if sx > 0 else 0.45 * size
        y = 1 - 0.95 * size if sy > 0 else 1.05 * size
        p.go((x - p.at[0]) / size, (y - p.at[1]) / size, 0.8).hold("open", 0.5)
        assert p.brain.cursor == pytest.approx(((sx + 1) / 2, (sy + 1) / 2), abs=0.02)


def test_mao_parada_cursor_parado():
    p = Person(noise=0.0012).take()
    p.hold("point", 0.5).did.clear()
    p.hold("point", 2)
    for axis in (1, 2):
        values = [a[axis] for a in p.did if a[0] == "move"]
        assert (max(values) - min(values)) * 1920 < 14


def test_anda_para_o_mesmo_lado_que_a_mao():
    p = Person().take()
    p.go(0.8, 0.3, 0.5).hold("open", 0.2)
    assert p.brain.cursor[0] > 0.65 and p.brain.cursor[1] > 0.55


# ── cliques ───────────────────────────────────────────────────────────────────


def test_clique_vai_para_onde_estava_apontado():
    """Ao fechar a pinça a mão desce um pouco. O clique não desce junto."""
    p = Person().take().hold("open", 0.3)
    aimed = p.brain.cursor
    x, y = p.at
    for i in range(1, 5):
        p.at = (x, y + 0.012 * i)
        p.frame(shape("open", "ok", i / 4))
    p.pose = "ok"
    p.hold("ok", 0.15).turn("open")
    assert p.names() == ["down", "up"]
    where = p.did[p.did.index(("down",)) - 1]
    assert where[1:] == pytest.approx(aimed, abs=0.012)
    between = p.did[p.did.index(("down",)):p.did.index(("up",))]
    assert between == [("down",)]  # parado enquanto aperta


def test_duplo_clique_no_mesmo_ponto():
    p = Person().take()
    p.turn("ok", 0.1).turn("open", 0.1).turn("ok", 0.1).turn("open", 0.1)
    spots = [p.did[i - 1] for i, a in enumerate(p.did) if a == ("down",)]
    assert len(spots) == 2 and spots[0] == spots[1]


def test_arrastar():
    p = Person().take().turn("ok").hold("ok", 0.4)
    assert p.brain.mode == "pinch"
    p.go(1.2, 0, 0.6)
    assert p.brain.mode == "drag" and p.brain.cursor[0] > 0.6
    p.turn("open")
    assert p.names() == ["down", "up"]


def test_segurar_com_a_mao_tremendo_nao_arrasta():
    p = Person(noise=0.003).take().turn("ok")
    start = p.brain.cursor
    p.hold("ok", 1.5)
    assert p.brain.cursor == start and p.brain.mode == "pinch"


def test_botao_direito_uma_vez_so():
    p = Person().take().turn("right").hold("right", 0.6).turn("open").hold("open", 0.3)
    assert p.names() == ["right"]


# ── os outros sinais ──────────────────────────────────────────────────────────


def _total(p, name):
    return sum(a[1] for a in p.did if a[0] == name)


@pytest.mark.parametrize("dx, dy, name, sign", [
    (0, -0.6, "scroll", 1), (0, 0.6, "scroll", -1), (0.7, 0, "hscroll", 1)])
def test_rolar(dx, dy, name, sign):
    p = Person().take().turn("two").hold("two", 0.3)
    p.go(dx, dy, 0.2).hold("two", 0.6)
    assert set(p.names()) == {name} and _total(p, name) * sign > 2


def test_rolar_mais_longe_e_mais_rapido_e_parado_nao_rola():
    totals = []
    for far in (0, 0.4, 1.0):
        p = Person().take().turn("two").hold("two", 0.3).go(0, -far, 0.2).hold("two", 1)
        totals.append(_total(p, "scroll"))
    assert totals[0] == 0 < totals[1] * 2 < totals[2]


@pytest.mark.parametrize("dx, dy, key", [
    (0, -1.4, "tasks"), (0, 1.4, "desktop"), (1.4, 0, "switch"), (-1.4, 0, "switch")])
def test_tres_dedos_como_no_touchpad(dx, dy, key):
    p = Person().take().turn("three").hold("three", 0.2).go(dx, dy, 0.25).hold("three", 0.4)
    assert p.did[-1:] == [("key", key)] and p.names() == ["key"]


def test_volume_sobe_e_desce():
    p = Person().take().turn("shaka").hold("shaka", 0.2).go(0, -0.8, 0.5)
    assert 4 <= _total(p, "volume") <= 6
    p.did.clear()
    p.go(0, 0.8, 0.5)
    assert -6 <= _total(p, "volume") <= -4


@pytest.mark.parametrize("pose, action, short", [
    ("thumb", ("key", "play"), 0.4), ("rock", ("routine",), 0.6)])
def test_segurar_o_sinal_vale_uma_vez(pose, action, short):
    p = Person().take().turn(pose).hold(pose, short).turn("open").hold("open", 0.3)
    assert p.names() == []
    p.turn(pose).hold(pose, 3)
    assert [a for a in p.did if a[0] != "move"] == [action]


def test_zoom_com_as_duas_palmas():
    def other(x):
        return [hand(SHAPES["open"], at=(x, 0.5), side="Left")]

    p = Person().take()
    p.at = (0.9, 0.5)
    p.brain._path.append((p.t, 0.9, 0.5))
    for i in range(45):
        p.others = other(0.5 - 0.32 * max(0, i - 15) / 30)
        p.frame(shape("open"))
    assert p.brain.mode == "zoom" and _total(p, "zoom") >= 2 and "down" not in p.names()
    p.did.clear()
    for i in range(30):
        p.others = other(0.18 + 0.32 * i / 30)
        p.frame(shape("open"))
    assert _total(p, "zoom") <= -2 and "move" not in {a[0] for a in p.did}


def test_qualquer_confusao_termina_com_o_botao_solto():
    """Dois minutos de sinais ao acaso, com ruído forte e a mão sumindo."""
    for seed in range(6):
        p = Person(noise=0.004)
        p.rng = random.Random(seed)
        rng = random.Random(seed)
        for _ in range(120):
            step = rng.random()
            if step < 0.45:
                p.turn(rng.choice(list(SHAPES)), rng.uniform(0.03, 0.3))
            elif step < 0.8:
                p.go(rng.uniform(-1.5, 1.5), rng.uniform(-1, 1), rng.uniform(0.1, 0.6))
                p.at = (min(1.2, max(0.1, p.at[0])), min(0.9, max(0.1, p.at[1])))
            elif step < 0.9:
                p.hold(None, rng.uniform(0.1, 0.8))
            else:
                p.did += p.brain.mouse_moved(p.t)
        p.hold(None, 1)
        presses = [n for n in p.names() if n in ("down", "up")]
        assert presses == ["down", "up"] * (len(presses) // 2) and not p.brain.engaged
        assert all(0 <= v <= 1 for a in p.did if a[0] == "move" for v in a[1:])


# ── mouse ─────────────────────────────────────────────────────────────────────


def test_estrutura_do_windows_tem_o_tamanho_certo():
    """Errada, o SendInput recusa tudo sem dizer por quê."""
    *_, Input = pointer._structs()
    assert ctypes.sizeof(Input) == (40 if ctypes.sizeof(ctypes.c_void_p) == 8 else 28)


def test_atalhos_soltam_o_que_apertam(monkeypatch):
    sent = []
    monkeypatch.setattr(pointer, "_windows", lambda: True)
    monkeypatch.setattr(pointer, "_send", lambda events: sent.append(events) or True)
    for name in pointer._KEYS:
        pointer.shortcut(name)
        down = [e[1] for e in sent[-1] if not e[2] & 2]
        assert down == [e[1] for e in sent[-1] if e[2] & 2][::-1]
    pointer.zoom(-2)
    assert sent[-1] == [("key", 0x11, 0), ("mouse", 0x0800, -240), ("key", 0x11, 2)]
    pointer.volume(2)
    assert [e[1] for e in sent[-1]] == [0xAF] * 4
    pointer.right_click()
    assert sent[-1] == [("mouse", 8, 0), ("mouse", 16, 0)]


class FakePointer:
    def __init__(self):
        self.xy, self.did = (100, 100), []

    def area(self, everything=False):
        return (-3840, 0, 5760, 1080) if everything else (0, 0, 1920, 1080)

    def position(self):
        return self.xy

    def move(self, x, y):
        self.xy = (round(x), round(y))

    def __getattr__(self, name):
        return lambda *a, **k: self.did.append((name, *a))


@pytest.fixture
def mouse():
    p = FakePointer()
    made = []

    def make(practice=False, everything=False):
        m = gesture_worker.Mouse(p, practice, everything)
        made.append(m)
        return m, p

    yield make
    for m in made:
        m.close()


def test_mouse_chega_aos_poucos_mas_clica_no_alvo(mouse):
    m, p = mouse()
    assert m.begin() == pytest.approx((100 / 1920, 100 / 1080))
    m.do(("move", 1.0, 0.5))
    m.do(("down",))
    assert p.xy == (1919, 540) and p.did == [("button", True)]
    m.do(("move", 0.0, 0.5))
    time.sleep(0.25)
    assert abs(p.xy[0]) <= 1 and not m.touched
    m.close()
    assert p.did == [("button", True), ("button", False)]  # nunca fica apertado


def test_mouse_percebe_a_mao_da_pessoa(mouse):
    m, p = mouse()
    m.begin()
    m.do(("move", 0.5, 0.5))
    time.sleep(0.25)
    p.xy = (p.xy[0] + 40, p.xy[1])
    m.do(("move", 0.5, 0.5))
    time.sleep(0.1)
    assert m.touched and p.xy[0] >= 998  # e não briga com ela


def test_treino_nao_encosta_no_mouse(mouse):
    m, p = mouse(practice=True)
    m.begin()
    for action in (("move", 0.9, 0.9), ("down",), ("up",), ("right",), ("scroll", 3),
                   ("key", "desktop"), ("zoom", 1), ("volume", 2)):
        m.do(action)
    time.sleep(0.1)
    m.close()
    assert p.xy == (100, 100) and p.did == []


def test_todos_os_monitores(mouse):
    m, p = mouse(everything=True)
    m.begin()
    m.do(("move", 0.0, 0.0))
    m.do(("right",))
    assert p.xy == (-3840, 0)


# ── o processo ────────────────────────────────────────────────────────────────


@pytest.fixture
def worker(monkeypatch):
    """O processo inteiro, com câmera e rastreador de mentira."""
    said, pointer_, script = [], FakePointer(), []
    looks = []

    class Camera:
        file, ok, closed = True, True, 0
        ways = staticmethod(lambda source: [("ANY", True), ("ANY", False)])

        def __init__(self, source=None, path="", tune=False):
            Camera.source, self.tune = source, tune

        def read(self):
            if Camera.source == 9:
                return None
            if not script:
                return None
            return types.SimpleNamespace(shape=(480, 640, 3), hands=script.pop(0))

        def close(self):
            Camera.closed += 1

    class Tracker:
        def __init__(self, hands):
            self.hands = hands

        def close(self):
            pass

    def look(tracker, frame, ms):
        looks.append(tracker.hands)
        return [("Right", [(1 - x / (4 / 3), y) for x, y in h.points]) for h in frame.hands]

    monkeypatch.setattr(gesture_worker, "Camera", Camera)
    monkeypatch.setattr(gesture_worker, "_load_tracker", lambda model: (Tracker, look))

    def run(frames, **config):
        script[:] = [[]] + frames
        w = gesture_worker.Worker({"model": "x", "camera": 0, **config}, said.append, pointer_)
        w.run(listen=False)
        return said, pointer_, looks

    run.camera = Camera
    return run


def _frames(*steps):
    rng = random.Random(3)
    out = []
    for name, other, n in steps:
        for i in range(1, n + 1):
            out.append([hand(shape(name, other, i / n), noise=0.0008, rng=rng)])
    return out


def test_processo_clica_e_conta_o_que_fez(worker):
    said, p, looks = worker(_frames(("open", None, 25), ("open", "ok", 4), ("ok", None, 5),
                                    ("ok", "open", 4), ("open", None, 5)))
    assert said[:3] == [{"step": "tracker"}, {"step": "camera"}, {"state": "ready"}]
    assert p.did == [("button", True), ("button", False)]
    lines = [x for x in said if "mode" in x]
    assert {"idle", "move", "pinch"} <= {x["mode"] for x in lines}
    assert len(lines[-1]["hand"]) == 42 and json.dumps(lines)
    assert looks.count(2) < looks.count(1) / 3  # a segunda mão custa caro


def test_processo_solta_o_botao_se_acabar_no_meio(worker):
    _, p, _ = worker(_frames(("open", None, 25), ("open", "ok", 4), ("ok", None, 5)))
    assert p.did == [("button", True), ("button", False)]


def test_sem_webcam_explica(worker, monkeypatch):
    monkeypatch.setattr(worker.camera, "read", lambda self: None)
    said, _, _ = worker([])
    assert "webcam" in said[-1]["error"]
    assert worker.camera.closed == 8  # os dois jeitos, em quatro câmeras


def test_webcam_que_abre_sem_imagem_e_tentada_de_outro_jeito(worker, monkeypatch):
    read = worker.camera.read
    monkeypatch.setattr(worker.camera, "read", lambda self: None if self.tune else read(self))
    said, _, _ = worker([])
    assert {"state": "ready"} in said and worker.camera.source == 0


def test_so_le_a_entrada_quando_ha_o_que_ler(monkeypatch):
    """No Windows, uma leitura à espera trava as bibliotecas que carregam depois."""
    out, into = os.pipe()
    real, sizes = os.read, []
    waiting = gesture_worker._peek(out)
    monkeypatch.setattr(gesture_worker.os, "read",
                        lambda fd, n: sizes.append(waiting()) or real(fd, n))
    orders, ended = collections.deque(), threading.Event()
    t = threading.Thread(target=gesture_worker._listen, args=(orders, ended, out), daemon=True)
    t.start()
    for piece in (b"camera o", b"ff\r\ncamera on\r\nst", b"op\r\nnada\r\n"):
        time.sleep(0.12)
        os.write(into, piece)
    t.join(3)
    assert ended.is_set() and list(orders)[:3] == ["camera off", "camera on", "stop"]
    assert len(sizes) == 3 and all(sizes)
    os.close(into)
    os.close(out)


def test_entrada_fechada_encerra():
    out, into = os.pipe()
    ended = threading.Event()
    os.close(into)
    gesture_worker._listen(collections.deque(), ended, out)
    assert ended.is_set()
    os.close(out)


def test_as_bibliotecas_carregam_com_a_entrada_aberta(root):
    """O defeito de verdade, que só aparece no Windows: import que nunca volta."""
    code = """
import collections, sys, threading, time
from core import gesture_worker
threading.Thread(target=gesture_worker._listen,
                 args=(collections.deque(), threading.Event()), daemon=True).start()
time.sleep(0.3)
import numpy, cv2
print("carregou", flush=True)
"""
    process = subprocess.Popen([sys.executable, "-c", code], cwd=root, stdin=subprocess.PIPE,
                               stdout=subprocess.PIPE, text=True)
    try:
        line = []
        t = threading.Thread(target=lambda: line.append(process.stdout.readline()), daemon=True)
        t.start()
        t.join(60)
        assert line and line[0].strip() == "carregou"
    finally:
        process.kill()
        process.wait()


# ── ligar e desligar ──────────────────────────────────────────────────────────

FAKE = """
import json, sys, time
def say(**k): print(json.dumps(k), flush=True)
config = json.loads(sys.argv[-1]); how = config["camera"]
if how == 7: say(error="sem webcam"); sys.exit()
if how == 6: time.sleep(30)
if how == 3: time.sleep(0.6)
if how == 2: say(step="camera"); time.sleep(30)
say(state="ready")
say(mode="move", on=True, p=0, hand=[0]*42, events=[["engaged"]])
if how == 5: sys.exit(1)
if how == 4: say(mode="routine", on=True, p=0, events=[["routine"]])
for line in sys.stdin:
    line = line.strip()
    if line == "camera off": say(state="lent")
    if line == "camera on": say(state="ready"); say(mode="move", on=False, p=0.5)
    if line == "stop": break
"""


@pytest.fixture
def engine(monkeypatch):
    """gestures.py de verdade, com outro programa no lugar do rastreador."""
    popen, launched = subprocess.Popen, []

    def launch(cmd, **k):
        launched.append(cmd)
        return popen([sys.executable, "-c", FAKE, cmd[-1]], **k)

    camera = [0]
    monkeypatch.setattr(gestures, "ready_to_use", lambda: True)
    monkeypatch.setattr(gestures, "_camera", lambda: camera[0])
    monkeypatch.setattr(gestures.subprocess, "Popen", launch)
    monkeypatch.setattr(gestures, "_listeners", [])
    monkeypatch.setattr(gestures, "_player", None)
    gestures.launched, gestures.which = launched, camera
    seen = []
    gestures.subscribe(seen.append)
    gestures.seen = seen
    yield gestures
    gestures.stop()


def _until(check, seconds=5):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if check():
            return True
        time.sleep(0.01)
    return False


def test_liga_conta_e_desliga(engine):
    assert engine.start() == (True, "") and engine.running()
    assert engine.launched[0][1:3] == ["-m", "core.gesture_worker"]
    assert _until(lambda: any(e == ["engaged"] for s in engine.seen for e in s.get("events", [])))
    assert engine.start() == (True, "") and len(engine.launched) == 1  # já estava
    engine.start(practice=True)
    assert len(engine.launched) == 2 and engine.state()["practice"]
    process = engine._process
    assert engine.stop() and process.poll() is not None and not engine.running()
    assert not engine.stop()


def test_erros_chegam_a_pessoa(engine):
    engine.which[0] = 7
    assert engine.start() == (False, "sem webcam") and not engine.running()
    engine.which[0] = 6
    assert "rastreador" in engine.start(timeout=0.3)[1]
    assert not engine.state()["starting"] and "rastreador" in engine.state()["error"]
    engine.which[0] = 2
    assert "webcam" in engine.start(timeout=1.5)[1] and engine._process is None


def test_dois_cliques_esperam_o_mesmo_processo(engine):
    """O segundo respondia "ligado" com a câmera ainda fechada."""
    engine.which[0], ended = 3, []

    def go(practice=False, **k):
        ended.append((engine.start(practice, **k), engine.running()))

    threads = [threading.Thread(target=go) for _ in range(2)]
    for t in threads:
        t.start()
    assert _until(lambda: engine.state()["starting"])
    for t in threads:
        t.join(5)
    assert ended == [((True, ""), True)] * 2 and len(engine.launched) == 1
    assert any(s["starting"] and not s["running"] for s in engine.seen)
    assert not engine.state()["starting"]


def test_desligar_ou_trocar_enquanto_liga(engine):
    engine.which[0], first = 6, []
    t = threading.Thread(target=lambda: first.append(engine.start(timeout=20)))
    t.start()
    assert _until(lambda: engine._process is not None)
    assert engine.stop()
    t.join(5)
    assert first == [(False, "foi desligado antes de terminar de ligar")]
    t = threading.Thread(target=lambda: first.append(engine.start(timeout=20)))
    t.start()
    assert _until(lambda: engine._process is not None)
    engine.which[0] = 0
    assert engine.start(practice=True) == (True, "")
    t.join(5)
    assert not first[1][0] and engine.running() and engine.state()["practice"]


def test_o_guia_abre_uma_vez_so(engine):
    engine.guide()
    engine.start()
    assert sum(s["events"] == [["guide"]] for s in engine.seen) == 1


def test_processo_que_morre_nao_fica_marcado_como_ligado(engine):
    engine.which[0] = 5
    log = []
    engine.start(player=types.SimpleNamespace(write_log=log.append))
    assert _until(lambda: not engine.running() and log) and "fechou sozinho" in log[0]


def test_empresta_a_camera_e_pega_de_volta(engine):
    engine.lend_camera()  # desligado: nada
    engine.start()
    began = time.monotonic()
    engine.lend_camera()
    engine.lend_camera()
    assert engine._lent and time.monotonic() - began < 1.5
    engine.take_back_camera()
    assert _until(lambda: engine.seen[-1].get("p") == 0.5) and not engine._lent


def test_jarvis_olha_pela_mesma_webcam(engine, monkeypatch):
    from actions import screen_processor as s

    order = []
    monkeypatch.setattr(engine, "lend_camera", lambda: order.append("empresta"))
    monkeypatch.setattr(engine, "take_back_camera", lambda: order.append("devolve"))
    monkeypatch.setattr(s, "_CV2", True)
    monkeypatch.setattr(s, "_get_camera_index", lambda: order.append("usa") or 1 / 0)
    with pytest.raises(ZeroDivisionError):
        s._capture_camera()
    assert order == ["empresta", "usa", "devolve"]


def test_chifrinho_roda_a_rotina_escolhida(engine):
    from memory.config_manager import save_plugin_config

    ran = []
    toolbox.bind(lambda name, args: ran.append((name, args)) or "status=done", lambda: [])
    engine.which[0] = 4
    engine.start()
    assert not _until(lambda: ran, 0.5)  # nenhuma escolhida: nada
    save_plugin_config("gestures", {"routine": "modo trabalho"})
    engine.stop()
    engine.start()
    assert _until(lambda: ran) and ran == [("routines", {"action": "run", "name": "modo trabalho"})]
    assert _until(lambda: history.entries()) and history.entries()[0]["via"] == "gesto"


# ── instalar ──────────────────────────────────────────────────────────────────


def test_instalar_espera_o_botao(screen, monkeypatch):
    from plugins.gesture_control import run

    did = []
    monkeypatch.setattr(gestures, "ready_to_use", lambda: False)
    monkeypatch.setattr(gestures, "install", lambda say: did.append("instalou") or (True, ""))
    monkeypatch.setattr(gestures, "start", lambda *a, **k: did.append("ligou") or (True, ""))
    assert "[CONFIRMATION_PENDING]" in run({}) and did == []
    assert "não é enviada nem gravada" in confirm.current()["detail"]
    screen.press(True)
    assert did == ["instalou", "ligou"]


def test_instalar_nao_mexe_no_opencv(monkeypatch, tmp_path):
    ran = []
    monkeypatch.setattr(gestures, "MODEL", tmp_path / "m.task")
    monkeypatch.setattr(gestures, "installed", lambda name: bool(ran))
    monkeypatch.setattr(gestures, "_download_model", lambda: gestures.MODEL.touch())
    monkeypatch.setattr(gestures.subprocess, "run", lambda cmd, **k: ran.append(cmd) or
                        types.SimpleNamespace(returncode=0, stderr=""))
    assert gestures.install(lambda text: None) == (True, "")
    assert "--no-deps" in ran[0] and not any("opencv" in x for x in ran[0])
    monkeypatch.setattr(gestures, "installed", lambda name: False)
    monkeypatch.setattr(gestures.subprocess, "run", lambda cmd, **k:
                        types.SimpleNamespace(returncode=1, stderr="x\nERROR: sem internet\n"))
    assert gestures.install(lambda text: None) == (False, "o pip falhou: ERROR: sem internet")


def test_modelo_errado_nao_e_aceito(monkeypatch, tmp_path):
    monkeypatch.setattr(gestures, "MODEL", tmp_path / "models" / "m.task")
    good = tmp_path / "good.zip"
    with zipfile.ZipFile(good, "w") as z:
        z.writestr("hand_detector.tflite", "a")
        z.writestr("hand_landmarks_detector.tflite", "b")

    class Reply:
        body = b"<html>erro</html>"

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def raise_for_status(self):
            pass

        def iter_content(self, size):
            yield self.body

    monkeypatch.setattr("requests.get", lambda url, **k: Reply())
    with pytest.raises(ValueError, match="não é o modelo"):
        gestures._download_model()
    assert not gestures.MODEL.exists()
    Reply.body = good.read_bytes()
    gestures._download_model()
    assert gestures.MODEL.read_bytes() == Reply.body


def test_plugin(engine):
    from plugins import gesture_control as g

    assert "running=false" in g.run({"action": "status"})
    assert g.run({"action": "practice"}).startswith("status=started")
    assert "practice=true" in g.run({"action": "status"})
    assert g._apply({}) == (True, "Aplicado.") and gestures.state()["practice"]
    assert "was_running=true" in g.run({"action": "stop"})
    assert "Joinha = toca ou pausa" in g.run({"action": "guide"})
    assert engine.seen[-1]["events"] == [["guide"]]
    assert g.run({"action": "voar"}).startswith("status=failed")


# ── na tela ───────────────────────────────────────────────────────────────────


@pytest.fixture
def hud():
    pytest.importorskip("PyQt6")
    from PyQt6.QtGui import QColor
    from PyQt6.QtWidgets import QApplication

    from core.gesture_hud import GestureHud

    app = QApplication.instance() or QApplication([])
    h = GestureHud(lambda: (QColor("#00d4ff"), QColor("#ff6b00"), QColor("#00060a")), "Arial")
    yield h
    h.close()
    app.processEvents()


def test_desenho_nao_recebe_clique_e_some_sozinho(hud):
    from PyQt6.QtCore import Qt
    from PyQt6.QtTest import QTest

    for w in (hud.reticle, hud.panel):
        assert w.windowFlags() & Qt.WindowType.WindowTransparentForInput
        assert w.windowFlags() & Qt.WindowType.WindowDoesNotAcceptFocus
    points = [v for point in SHAPES["open"] for v in point]
    hud.update_state({"running": True, "on": True, "mode": "drag", "p": 1, "hand": points,
                      "events": [["down"]]})
    QTest.qWait(80)
    assert hud.reticle.isVisible() and hud.panel.isVisible()
    assert not hud.reticle.grab().isNull() and not hud.panel.grab().isNull()
    hud.update_state({"running": True, "on": False, "mode": "idle", "p": 0, "hand": None})
    QTest.qWait(1700)
    assert not hud.reticle.isVisible() and not hud.panel.isVisible()
    assert not hud._timer.isActive()  # nada na tela, nada gastando


def test_painel_da_mao_e_opcional(hud):
    points = [v for point in SHAPES["open"] for v in point]
    hud.update_state({"running": True, "on": True, "mode": "move", "hand": points}, False)
    assert hud.reticle.isVisible() and not hud.panel.isVisible()


def test_treino_move_a_mira_e_nao_o_cursor(hud):
    hud.update_state({"running": True, "practice": True, "on": True, "mode": "move",
                      "at": [1.0, 0.0], "hand": None})
    assert hud.cursor().x() > 0 and hud.cursor().y() == 0 and hud.label().startswith("TREINO")


def test_desligado_nao_existe_nada():
    assert threading.active_count() < 50 and gestures._process is None
    assert not gestures.running() and Brain().engaged is False
    assert math.isclose(Brain().progress, 0)
