"""
core/gesture_worker.py — a câmera, o rastreador de mãos e o mouse, num processo à parte.

    python -m core.gesture_worker '{"model": "...", "camera": 0}'

POR QUE SEPARADO
    Um defeito na câmera ou no rastreador, que são código nativo, derrubaria o JARVIS
    junto. Aqui derruba só os gestos. E a conta de cada quadro não disputa a vez com
    a voz nem com a interface. Desligado, não existe processo nenhum.

O QUE GASTA
    Procurando uma mão, olha 10 vezes por segundo. No controle, todo quadro. A segunda
    mão dobra a conta, então só é procurada enquanto a palma está aberta (é o que pode
    virar zoom).

O QUE SAI DAQUI
    Pela saída padrão, uma linha JSON por vez: o estado e os 21 pontos da mão, para o
    desenho na tela. A imagem da câmera não sai deste processo nem é gravada.

COMO TERMINA
    "stop" na entrada, ou a entrada fechar, que é o que acontece se o JARVIS morrer.
    Em qualquer saída, o botão do mouse é solto.

NUNCA FICAR PARADO LENDO A ENTRADA
    No Windows, uma leitura pendente num pipe segura qualquer outra chamada sobre ele,
    e várias bibliotecas (a do OpenCV é uma) consultam a entrada padrão ao carregar. A
    versão que lia com `for line in sys.stdin` travava no `import` para sempre, sem
    erro nenhum. Por isso _listen pergunta antes se há algo para ler.
"""

from __future__ import annotations

import faulthandler
import json
import os
import sys
import threading
import time
import types
from collections import deque

SEARCH_FPS = 10
LOOK_FOR_SECOND = 6      # a cada quantos quadros procura a outra mão
TOUCHED_PX = 6           # o cursor andou isto sem ser por nós: é o mouse de verdade
LISTEN_S = 0.05          # de quanto em quanto tempo olha se chegou uma ordem
STUCK_S = 15             # abrindo há mais do que isto: anota no log onde está parado
FIRST_FRAME_S = 2        # webcam que abre e não manda imagem em tanto tempo não serve


def _note(text) -> None:
    """Uma linha no models/gestos.log, que é a saída de erro deste processo."""
    if sys.stderr is not None:
        print(f"{time.strftime('%H:%M:%S')}  {text}", file=sys.stderr, flush=True)


def _load_tracker(model: str):
    """mediapipe sem o matplotlib, que ele importa só para uma função de desenho que
    não usamos: são 30 MB e um segundo a menos."""
    if "matplotlib" not in sys.modules:
        pyplot = types.ModuleType("matplotlib.pyplot")
        fake = types.ModuleType("matplotlib")
        fake.pyplot = pyplot
        sys.modules["matplotlib"], sys.modules["matplotlib.pyplot"] = fake, pyplot
    import mediapipe as mp
    from mediapipe.tasks.python import BaseOptions, vision

    # Pelos bytes: um caminho com acento no nome do usuário não abre no Windows.
    with open(model, "rb") as f:
        data = f.read()

    def make(hands: int):
        return vision.HandLandmarker.create_from_options(vision.HandLandmarkerOptions(
            base_options=BaseOptions(model_asset_buffer=data),
            running_mode=vision.RunningMode.VIDEO, num_hands=hands,
            min_hand_detection_confidence=0.6, min_tracking_confidence=0.5))

    def look(tracker, rgb, ms: int):
        found = tracker.detect_for_video(mp.Image(image_format=mp.ImageFormat.SRGB, data=rgb), ms)
        return [(sides[0].category_name, [(p.x, p.y) for p in points])
                for sides, points in zip(found.handedness, found.hand_landmarks)]

    return make, look


class Camera:
    """A webcam, ou um vídeo nos testes."""

    @staticmethod
    def ways(source) -> list[tuple[str, bool]]:
        """Os jeitos de abrir, do melhor para o que resta: (caminho, pedir 640x480 a 30)."""
        if isinstance(source, str):
            return [("ANY", False)]
        if sys.platform == "win32":
            return [("DSHOW", True), ("DSHOW", False), ("MSMF", False)]
        return [("ANY", True), ("ANY", False)]

    def __init__(self, source, path: str, tune: bool):
        # Sem isto, abrir pelo MSMF pode levar até um minuto.
        os.environ.setdefault("OPENCV_VIDEOIO_MSMF_ENABLE_HW_TRANSFORMS", "0")
        import cv2

        self._cv2, self.file = cv2, isinstance(source, str)
        self._cap = cv2.VideoCapture(source, getattr(cv2, "CAP_" + path))
        if tune and self._cap.isOpened():
            # MJPG primeiro: sem compressão, muita webcam só entrega 15 quadros.
            self._cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))
            self._cap.set(cv2.CAP_PROP_FRAME_WIDTH, 640)
            self._cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 480)
            self._cap.set(cv2.CAP_PROP_FPS, 30)
            self._cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)

    @property
    def ok(self) -> bool:
        return self._cap.isOpened()

    def skip(self) -> bool:
        return self._cap.grab()

    def read(self):
        """Um quadro RGB, com no máximo 480 linhas, ou None."""
        good, frame = self._cap.read()
        if not good or frame is None:
            return None
        height, width = frame.shape[:2]
        if height > 480:
            frame = self._cv2.resize(frame, (round(width * 480 / height), 480),
                                     interpolation=self._cv2.INTER_AREA)
        return self._cv2.cvtColor(frame, self._cv2.COLOR_BGR2RGB)

    def close(self) -> None:
        self._cap.release()


class Mouse:
    """Leva o cursor até onde a mão manda, mais vezes por segundo do que a câmera
    filma: 30 pulos por segundo dão para ver, 120 passos não."""

    def __init__(self, pointer, practice: bool, everything: bool):
        self._p, self.practice, self._everything = pointer, practice, everything
        self._lock = threading.Lock()
        self._goal: tuple[float, float] | None = None
        self._at: tuple[float, float] = (0.0, 0.0)
        self._ours: tuple[int, int] | None = None   # onde nós o deixamos
        self.pressed = False
        self.touched = False
        self.area = (0, 0, 1920, 1080)
        self._alive = True
        threading.Thread(target=self._glide, daemon=True, name="mouse").start()

    def begin(self) -> tuple[float, float]:
        """Olha em que monitor o cursor está. -> posição dele ali, de 0 a 1."""
        with self._lock:
            self.area = self._p.area(self._everything)
            x, y = self._p.position() or (self.area[0], self.area[1])
            self._at, self._ours, self._goal, self.touched = (x, y), None, None, False
            left, top, width, height = self.area
            return (min(1.0, max(0.0, (x - left) / width)),
                    min(1.0, max(0.0, (y - top) / height)))

    def _place(self, x: float, y: float) -> None:
        self._at = (x, y)
        if not self.practice:
            self._p.move(x, y)
            self._ours = self._p.position()

    def _glide(self) -> None:
        last = time.perf_counter()
        while self._alive:
            time.sleep(0.008)
            now = time.perf_counter()
            dt, last = now - last, now
            with self._lock:
                if self._goal is None:
                    continue
                if self._ours is not None and not self.practice:
                    real = self._p.position()
                    if real and max(abs(real[0] - self._ours[0]),
                                    abs(real[1] - self._ours[1])) > TOUCHED_PX:
                        self.touched, self._goal = True, None
                        continue
                (x, y), (gx, gy) = self._at, self._goal
                if abs(gx - x) + abs(gy - y) < 0.5:
                    continue
                k = 1 - pow(2.718, -dt / 0.022)
                self._place(x + (gx - x) * k, y + (gy - y) * k)

    def do(self, action: tuple) -> None:
        name, args = action[0], action[1:]
        with self._lock:
            if name == "move":
                left, top, width, height = self.area
                self._goal = (left + args[0] * (width - 1), top + args[1] * (height - 1))
                return
            if name in ("down", "right") and self._goal:
                self._place(*self._goal)  # o clique é no alvo, não no caminho até ele
            if name in ("down", "up"):
                self.pressed = name == "down"
            if name == "released":
                self._goal = self._ours = None
            if self.practice:
                return
            if name in ("down", "up"):
                self._p.button(name == "down")
            elif name == "right":
                self._p.right_click()
            elif name in ("scroll", "hscroll"):
                self._p.scroll(args[0], sideways=name == "hscroll")
            elif name in ("zoom", "volume"):
                getattr(self._p, name)(args[0])
            elif name == "key":
                self._p.shortcut(args[0])

    def close(self) -> None:
        self._alive = False
        with self._lock:
            if self.pressed and not self.practice:
                self._p.button(False)
            self.pressed = False


def _peek(fd: int):
    """-> função que diz quantos bytes dá para ler de fd sem esperar (0: nada ainda;
    None: o outro lado fechou)."""
    if sys.platform != "win32":
        import select

        return lambda: 65536 if select.select([fd], [], [], 0)[0] else 0

    import ctypes
    import msvcrt
    from ctypes import wintypes

    call = ctypes.WinDLL("kernel32").PeekNamedPipe
    call.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p,
                     ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
    call.restype = wintypes.BOOL
    pipe, size = msvcrt.get_osfhandle(fd), wintypes.DWORD()

    def waiting():
        return size.value if call(pipe, None, 0, None, ctypes.byref(size), None) else None

    return waiting


def _listen(orders: deque, ended: threading.Event, fd: int | None = None) -> None:
    """Passa as ordens adiante até "stop" ou até a entrada fechar. Só lê o que já
    chegou: ver "NUNCA FICAR PARADO LENDO A ENTRADA", lá em cima."""
    fd = sys.stdin.fileno() if fd is None else fd
    waiting, rest = _peek(fd), b""
    while not ended.is_set():
        size = waiting()
        if size == 0:
            ended.wait(LISTEN_S)
            continue
        data = os.read(fd, size) if size else b""
        if not data:
            break
        *lines, rest = (rest + data).split(b"\n")
        for line in lines:
            order = line.decode("utf-8", "replace").strip()
            orders.append(order)
            if order == "stop":
                ended.set()
    ended.set()


class Worker:
    def __init__(self, config: dict, say, pointer=None):
        from core import gesture_brain

        self._config, self._say = config, say
        self._gb = gesture_brain
        if pointer is None:
            from core import pointer
            pointer.prepare()
        self._pointer = pointer
        self._orders: deque = deque()
        self.ended = threading.Event()
        self.opening = True   # ainda não encostou no mouse
        self.mouse: Mouse | None = None
        self.stats = {"frames": 0, "looks": 0, "busy": 0.0}

    def _open(self) -> Camera | None:
        """A câmera das configurações; se ela não abrir, a primeira que abrir."""
        wanted = self._config.get("camera", 0)
        if isinstance(wanted, str):
            tries = [wanted]
        else:
            tries = [wanted, *(i for i in range(4) if i != wanted)]
        for source in tries:
            for path, tune in Camera.ways(source):
                camera = Camera(source, path, tune)
                works = camera.ok and self._first_frame(camera)
                _note(f"câmera {source} por {path}{', ajustada' if tune else ''}: " + (
                    "ok" if works else "abriu, sem imagem" if camera.ok else "não abriu"))
                if works:
                    return camera
                camera.close()
        return None

    @staticmethod
    def _first_frame(camera: Camera) -> bool:
        """Muita webcam entrega alguns quadros vazios antes do primeiro."""
        end = time.perf_counter() + FIRST_FRAME_S
        while camera.read() is None:
            if camera.file or time.perf_counter() > end:
                return False
            time.sleep(0.05)
        return True

    def _obey(self) -> None:
        _listen(self._orders, self.ended)
        if self.opening:
            os._exit(0)  # desistiram antes de abrir: não há o que soltar

    def run(self, listen: bool = True) -> None:
        if listen:
            threading.Thread(target=self._obey, daemon=True).start()
        self._say({"step": "tracker"})
        make, look = _load_tracker(self._config["model"])
        one, two = make(1), None
        self._say({"step": "camera"})
        camera = self._open()
        if camera is None:
            one.close()
            self._say({"error": "não consegui abrir a webcam. Ela existe, e nenhum outro "
                                "programa está usando?"})
            return
        self.opening = False
        faulthandler.cancel_dump_traceback_later()
        self.mouse = mouse = Mouse(self._pointer, bool(self._config.get("practice")),
                                   bool(self._config.get("all_screens")))
        brain = None
        self._say({"state": "ready"})
        n, began, blind_since, last_look, busy_until = 0, time.perf_counter(), None, 0.0, 0.0
        lent = shown = False
        try:
            while not self.ended.is_set():
                while self._orders:
                    order = self._orders.popleft()
                    if order == "camera off" and not lent:
                        lent = True
                        if brain:
                            for a in brain.release("câmera"):
                                mouse.do(a)
                        camera.close()
                        self._say({"state": "lent"})
                    elif order == "camera on" and lent:
                        camera, lent = self._open(), False
                        if camera is None:
                            self._say({"error": "não consegui reabrir a webcam"})
                            return
                        self._say({"state": "ready"})
                if lent:
                    self.ended.wait(0.05)
                    continue

                n += 1
                now = time.perf_counter() - began
                # Sem mão por perto, dois de cada três quadros nem são abertos.
                if not (brain and brain.engaged) and now > busy_until and not camera.file and (
                        now - last_look < 1 / SEARCH_FPS):
                    if not camera.skip():
                        time.sleep(0.02)
                    continue
                last_look = now
                frame = camera.read()
                now = n / 30 if camera.file else time.perf_counter() - began
                if frame is None:
                    if camera.file:
                        return
                    blind_since = blind_since or now
                    if now - blind_since > 4:
                        self._say({"error": "a webcam parou de mandar imagem"})
                        return
                    time.sleep(0.03)
                    continue
                blind_since = None
                height, width = frame.shape[:2]
                aspect = width / height
                if brain is None:
                    left, top, w, h = self._pointer.area(bool(self._config.get("all_screens")))
                    brain = self._gb.Brain(aspect, w / max(1, h),
                                           self._config.get("sensitivity", "média"),
                                           self._config.get("hand", "qualquer"))

                t0 = time.perf_counter()
                tracker = one
                if brain.wants_two or (
                        brain.could_be_two and n % LOOK_FOR_SECOND == 0):
                    two = two or make(2)
                    tracker = two
                found = look(tracker, frame, int(now * 1000))
                hands = [self._gb.Hand([((1 - x) * aspect, y) for x, y in points], side)
                         for side, points in found]
                self.stats["busy"] += time.perf_counter() - t0
                self.stats["looks"] += 1
                if hands:
                    busy_until = now + 1.5

                out = brain.mouse_moved(now) if mouse.touched else []
                mouse.touched = False
                cursor = (0.5, 0.5)
                if brain.greeting:
                    cursor = mouse.begin()
                    brain.screen = mouse.area[2] / max(1, mouse.area[3])
                out += brain.step(now, hands, cursor)
                for action in out:
                    mouse.do(action)
                self._report(brain, out, shown)
                shown = brain.hand is not None
        finally:
            self.stats["frames"] = n
            mouse.close()
            if camera is not None:
                camera.close()
            for tracker in (one, two):
                if tracker is not None:
                    tracker.close()

    def _report(self, brain, out: list[tuple], shown: bool) -> None:
        events = [list(a) for a in out if a[0] != "move"]
        hand = brain.hand
        if hand is None and not events and not shown:
            return
        line = {"mode": brain.mode, "on": brain.engaged, "p": round(brain.progress, 2)}
        if self.mouse.practice:
            line["at"] = [round(v, 4) for v in brain.cursor]
        if events:
            line["events"] = events
        if hand is not None:
            # Relativo à mão, para o desenho ficar do mesmo tamanho de perto e de longe.
            line["hand"] = [round(v * 100) for x, y in hand.points
                            for v in ((x - hand.x) / hand.size, (y - hand.y) / hand.size)]
        self._say(line)


def main() -> None:
    config = json.loads(sys.argv[1])
    lock = threading.Lock()
    _note(f"Python {sys.version.split()[0]}, {sys.platform}")
    try:  # se travar abrindo, ou se o código nativo cair, fica escrito em que linha foi
        faulthandler.enable()
        faulthandler.dump_traceback_later(STUCK_S, repeat=True)
    except (RuntimeError, ValueError, OSError):
        pass

    def say(line: dict) -> None:
        if "mode" not in line:
            _note(line)
        try:
            with lock:
                sys.stdout.write(json.dumps(line, ensure_ascii=True) + "\n")
                sys.stdout.flush()
        except (OSError, ValueError):
            worker.ended.set()  # ninguém mais está ouvindo

    worker = Worker(config, say)
    try:
        worker.run()
    except Exception as e:
        say({"error": f"o rastreador de mãos parou: {type(e).__name__}: {e}"[:300]})
    finally:
        if config.get("stats"):
            say({"stats": worker.stats})


if __name__ == "__main__":
    main()
