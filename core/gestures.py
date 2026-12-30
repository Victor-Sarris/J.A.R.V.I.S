"""
core/gestures.py — liga e desliga o controle por gestos, e conta aos outros como ele está.

Quem rastreia a mão e mexe no mouse é outro processo (core/gesture_worker.py). Aqui
fica o que o JARVIS precisa: instalar, ligar, desligar, emprestar a câmera e repassar
o estado para o desenho na tela (core/gesture_hud.py).

Tudo é opcional: sem instalar e sem ligar, isto é um módulo pequeno que não faz nada.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path
from typing import Callable

from core.lazyimport import installed

NS = "gestures"
_BASE = Path(__file__).resolve().parent.parent
MODEL = _BASE / "models" / "hand_landmarker.task"
LOG = MODEL.with_name("gestos.log")  # do último que foi ligado: em que passo está ou parou
_MODEL_URL = ("https://storage.googleapis.com/mediapipe-models/hand_landmarker/"
              "hand_landmarker/float16/1/hand_landmarker.task")
# Sem as dependências que ele declara: o opencv-contrib gravaria por cima do OpenCV que
# o JARVIS já usa, e o matplotlib não faz falta. Estas são as que ele realmente importa.
_PACKAGES = ("mediapipe>=1.5,<2", "absl-py>=2.3,<3", "flatbuffers>=25.9,<27")

_lock = threading.RLock()
_process: subprocess.Popen | None = None
_attempt: dict = {}  # a de _process: em que passo está e como terminou
_state: dict = {"running": False, "starting": False, "practice": False, "on": False,
                "mode": "idle", "error": ""}
STEP_S = 40  # quanto cada passo pode levar. O antivírus lê tudo na primeira vez
_STUCK = {"tracker": "o rastreador de mãos demorou demais para carregar",
          "camera": "a webcam demorou demais para responder. Se outro programa estiver "
                    "usando a câmera, feche e tente de novo"}
_lent = False
_lent_back = threading.Event()
_listeners: list[Callable[[dict], None]] = []
_player = None


# ── estado ────────────────────────────────────────────────────────────────────


def subscribe(on_change: Callable[[dict], None]) -> None:
    """on_change(estado) a cada quadro com mão, vindo de outra thread."""
    _listeners.append(on_change)


def unsubscribe(on_change: Callable[[dict], None]) -> None:
    if on_change in _listeners:
        _listeners.remove(on_change)


def state() -> dict:
    return dict(_state)


def running() -> bool:
    return bool(_state["running"])


def ready_to_use() -> bool:
    """Está instalado?"""
    return installed("mediapipe") and installed("absl") and MODEL.is_file()


def _tell(change: dict) -> None:
    _state.update(change)
    for fn in list(_listeners):
        try:
            fn({**_state, "events": [], **change})  # um evento vale uma vez só
        except Exception as e:
            print(f"[Gestures] {type(e).__name__}: {e}")


def settings() -> dict:
    from memory.config_manager import get_plugin_config

    return get_plugin_config(NS) or {}


# ── instalar ──────────────────────────────────────────────────────────────────


def _python(windowed: bool = False) -> str:
    """O Python deste JARVIS. No Windows, com ou sem janela de console."""
    exe = Path(sys.executable)
    if sys.platform == "win32":
        other = exe.with_name("pythonw.exe" if windowed else "python.exe")
        if other.exists():
            return str(other)
    return str(exe)


def _hidden() -> dict:
    return {"creationflags": subprocess.CREATE_NO_WINDOW} if sys.platform == "win32" else {}


def _looks_right(path: Path) -> bool:
    """O modelo é um zip com os dois rastreadores. Uma página de erro ou um download
    pela metade não passam daqui."""
    try:
        with zipfile.ZipFile(path) as z:
            return z.testzip() is None and {
                "hand_detector.tflite", "hand_landmarks_detector.tflite"} <= set(z.namelist())
    except (OSError, zipfile.BadZipFile):
        return False


def _download_model() -> None:
    import requests

    MODEL.parent.mkdir(parents=True, exist_ok=True)
    partial = MODEL.with_name(MODEL.name + ".part")
    with requests.get(_MODEL_URL, stream=True, timeout=20) as reply:
        reply.raise_for_status()
        with open(partial, "wb") as f:
            for chunk in reply.iter_content(1 << 16):
                f.write(chunk)
                if f.tell() > 40_000_000:
                    raise ValueError("arquivo maior do que o esperado")
    if not _looks_right(partial):
        raise ValueError("o arquivo baixado não é o modelo de mãos")
    os.replace(partial, MODEL)


def install(say: Callable[[str], None] = print) -> tuple[bool, str]:
    """Baixa o que faltar. Só é chamado pelo botão de confirmar."""
    if getattr(sys, "frozen", False):
        return False, "esta versão empacotada não consegue instalar pacotes"
    if not (installed("mediapipe") and installed("absl")):
        say("Baixando o rastreador de mãos (uns 35 MB)…")
        try:
            done = subprocess.run(
                [_python(), "-m", "pip", "install", "--no-deps", "--only-binary", ":all:",
                 "--disable-pip-version-check", *_PACKAGES],
                stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8",
                errors="replace", timeout=900, cwd=str(_BASE), **_hidden())
        except (OSError, subprocess.SubprocessError) as e:
            return False, f"o pip não rodou: {type(e).__name__}"
        if done.returncode:
            print(f"[Gestures] pip:\n{done.stderr}")
            last = [x for x in done.stderr.strip().splitlines() if x.strip()][-1:] or ["sem detalhe"]
            return False, f"o pip falhou: {last[0][:200]}"
        import importlib

        importlib.invalidate_caches()
    if not MODEL.is_file():
        say("Baixando o modelo de mãos (8 MB)…")
        try:
            _download_model()
        except Exception as e:
            return False, f"não consegui baixar o modelo: {type(e).__name__}: {e}"[:200]
    return (True, "") if ready_to_use() else (False, "instalei, mas o Python não encontrou o pacote")


# ── ligar e desligar ──────────────────────────────────────────────────────────


def _camera() -> int:
    chosen = str(settings().get("camera") or "").strip()
    if chosen.isdigit():
        return int(chosen)
    try:
        from memory.config_manager import load_api_keys

        return int(load_api_keys().get("camera_index", 0))
    except (TypeError, ValueError):
        return 0


def start(practice: bool = False, player=None, timeout: float = STEP_S) -> tuple[bool, str]:
    """(ligou, motivo). Espera a câmera abrir; quem chamar no meio disso espera junto."""
    global _player
    _player = player or _player
    with _lock:
        if _process is not None and _process.poll() is None and _attempt["practice"] != practice:
            stop()
        if _process is not None and _process.poll() is None:
            attempt = _attempt
        else:
            attempt, why = _launch(practice)
            if attempt is None:
                return False, why
    _tell({})
    return _wait(attempt, timeout)


def _launch(practice: bool) -> tuple[dict | None, str]:
    """Abre o processo. -> (a tentativa, ""), ou (None, por que não deu)."""
    global _process, _attempt, _lent
    if not ready_to_use():
        return None, "não está instalado"
    options = settings()
    config = {
        "model": str(MODEL), "camera": _camera(), "practice": practice,
        "sensitivity": options.get("sensitivity") or "média",
        "hand": options.get("hand") or "qualquer",
        "all_screens": bool(options.get("all_screens", False)),
    }
    _lent = False
    try:
        with _log_file() as log:
            process = subprocess.Popen(
                [_python(windowed=True), "-m", "core.gesture_worker", json.dumps(config)],
                cwd=str(_BASE), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=log, encoding="utf-8", errors="replace", bufsize=1, **_hidden())
    except OSError as e:
        return None, f"não consegui iniciar: {e}"
    attempt = {"process": process, "practice": practice, "ready": threading.Event(),
               "error": "", "step": "tracker", "since": time.monotonic()}
    _process, _attempt = process, attempt
    _state.update(starting=True, error="", on=False, mode="idle", practice=practice)
    threading.Thread(target=_read, args=(process, attempt), daemon=True, name="gestures").start()
    return attempt, ""


def _log_file():
    try:
        return open(LOG, "w", encoding="utf-8")
    except OSError:
        return open(os.devnull, "w")


def _wait(attempt: dict, timeout: float) -> tuple[bool, str]:
    """O fim desta tentativa. O prazo é de cada passo, não do total. Não segura _lock:
    dá para desligar no meio."""
    ready = attempt["ready"]
    while not ready.is_set():
        left = attempt["since"] + timeout - time.monotonic()
        if left <= 0:
            attempt["error"] = attempt["error"] or _STUCK[attempt["step"]]
            ready.set()
        ready.wait(max(0.0, left))
    if not attempt["error"]:
        return True, ""
    if _process is attempt["process"]:
        stop()
        _tell({"error": attempt["error"]})
    return False, attempt["error"]


def _read(process: subprocess.Popen, attempt: dict) -> None:
    """Uma linha por quadro, até o processo acabar."""
    for line in process.stdout:
        try:
            message = json.loads(line)
        except ValueError:
            continue
        if not isinstance(message, dict):
            continue
        if message.get("step") in _STUCK:
            attempt.update(step=message["step"], since=time.monotonic())
        elif "error" in message:
            attempt["error"] = str(message["error"])[:300]
            attempt["ready"].set()
        elif message.get("state") == "ready":
            if process is _process:  # aqui, e não em start(): se morrer logo em
                _tell({"running": True, "starting": False})  # seguida, "desligou"
            attempt["ready"].set()                           # chega depois de "ligou"
        elif message.get("state") == "lent":
            _lent_back.set()
        elif "mode" in message and process is _process:
            message.setdefault("hand", None)
            message.setdefault("events", [])
            _tell(message)
            for event in message["events"]:
                if event[:1] == ["routine"]:
                    threading.Thread(target=_routine, daemon=True).start()
    if process is not _process:  # foi desligado de propósito, ou outro tomou o lugar
        if not attempt["ready"].is_set():
            attempt["error"] = attempt["error"] or "foi desligado antes de terminar de ligar"
            attempt["ready"].set()
        return
    was, why = _state["running"], attempt["error"] or "o rastreador de mãos fechou sozinho"
    attempt["error"] = why
    attempt["ready"].set()
    _lent_back.set()
    _tell({"running": False, "starting": False, "on": False, "mode": "idle", "hand": None,
           "events": [], "error": why})
    if was and why and _player is not None:
        try:
            _player.write_log(f"SYS: Controle por gestos desligado: {why}.")
        except Exception:
            pass


def begin(practice: bool = False, player=None) -> str:
    """Liga, instalando antes se for preciso (com o botão de confirmar). -> resultado,
    no formato das ferramentas. É o que a voz e o botão da interface chamam."""
    from core import confirm
    from core.outcome import failed, started

    def _on() -> str:
        ok, why = start(practice, player)
        if not ok:
            return failed("gesture_control", why)
        return started("gesture_control", practice=practice or None,
                       next="mostre a palma aberta para a câmera, parada, por meio segundo; "
                            "punho fechado solta")

    if ready_to_use():
        return _on()

    def _install_and_start() -> str:
        def say(text: str) -> None:
            print(f"[Gestures] {text}")
            if player:
                player.write_log(f"SYS: {text}")

        ok, why = install(say)
        result = _on() if ok else failed("gesture_control", why)
        if player and hasattr(player, "request_say"):
            player.request_say(result)
        return result

    if getattr(sys, "frozen", False):
        return failed("gesture_control", "esta versão empacotada não consegue instalar pacotes")
    return confirm.request(
        key="gestures",
        title="Instalar o controle por gestos",
        detail="Baixa o rastreador de mãos do Google, uns 45 MB, e liga em seguida. "
               "A imagem da câmera é analisada aqui no PC e não é enviada nem gravada.",
        run=_install_and_start,
        seconds=180,
    )


def guide() -> None:
    """Pede para a interface abrir o guia dos gestos."""
    _tell({"events": [["guide"]]})


def stop() -> bool:
    """False se já estava desligado."""
    global _process, _lent
    with _lock:
        process, _process = _process, None
        _lent = False
        if process is None:
            return False
        # Já, e não depois de esperar: se ligarem de novo no meio, isto apagaria o novo.
        _tell({"running": False, "starting": False, "practice": False, "on": False,
               "mode": "idle", "hand": None, "error": ""})
    was = process.poll() is None
    try:
        if was:
            process.stdin.write("stop\n")
        process.stdin.close()
    except (OSError, ValueError):
        pass
    try:
        process.wait(3)
    except subprocess.TimeoutExpired:
        process.kill()
    return was


def _order(text: str) -> bool:
    process = _process
    if process is None or process.poll() is not None:
        return False
    try:
        process.stdin.write(text + "\n")
        process.stdin.flush()
        return True
    except (OSError, ValueError):
        return False


# ── a câmera é uma só ─────────────────────────────────────────────────────────


def lend_camera() -> None:
    """Quando o JARVIS precisa olhar pela webcam: o Windows não deixa dois programas
    abrirem a mesma. Não faz nada se os gestos estão desligados."""
    global _lent
    if not running() or _lent:
        return
    _lent_back.clear()
    if _order("camera off"):
        _lent = True
        _lent_back.wait(2)


def take_back_camera() -> None:
    global _lent
    if _lent:
        _lent = False
        time.sleep(0.2)  # o driver leva um instante para soltar
        _order("camera on")


# ── o chifrinho ───────────────────────────────────────────────────────────────


def _routine() -> None:
    name = str(settings().get("routine") or "").strip()
    if not name:
        return
    from core import history, toolbox

    args = {"action": "run", "name": name}
    began = time.monotonic()
    result = str(toolbox.run("routines", args))
    history.record("routines", args, result, time.monotonic() - began, via="gesto")
