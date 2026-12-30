"""
Os testes rodam numa CÓPIA do código, numa pasta temporária.

Quase todo módulo daqui acha a pasta do projeto a partir do próprio arquivo e grava
nela: memória, chaves, celulares pareados, histórico. Rodando na cópia, nenhum teste
consegue ler nem estragar os dados de verdade, nem se tiver um erro.

Também não há como um teste mexer no computador: mouse, teclado e som são de mentira,
e a rede só alcança a própria máquina.
"""

import atexit
import importlib.machinery
import json
import os
import shutil
import socket
import sys
import tempfile
import time
import types
from pathlib import Path

import pytest

SOURCE = Path(__file__).resolve().parent.parent
ROOT = Path(tempfile.mkdtemp(prefix="jarvis-testes-"))
atexit.register(shutil.rmtree, ROOT, ignore_errors=True)

_CODE = {".py", ".txt", ".html", ".js", ".webmanifest", ".png", ".obj", ".ttf"}


def _copy() -> None:
    for folder in ("actions", "core", "dashboard", "plugins", "providers", "memory"):
        for f in (SOURCE / folder).rglob("*"):
            # Da pasta da memória, só o código. Os dados nem chegam a ser abertos.
            if f.suffix.lower() in _CODE and "__pycache__" not in f.parts and (
                folder != "memory" or f.suffix == ".py"
            ):
                to = ROOT / f.relative_to(SOURCE)
                to.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(f, to)
    for name in ("main.py", "ui.py"):
        shutil.copyfile(SOURCE / name, ROOT / name)
    (ROOT / "config").mkdir()
    if (SOURCE / "config" / "__init__.py").exists():
        shutil.copyfile(SOURCE / "config" / "__init__.py", ROOT / "config" / "__init__.py")


_copy()
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path[:] = [str(ROOT)] + [p for p in sys.path if Path(p or ".").resolve() != SOURCE]


# ── mouse, teclado, área de transferência e som de mentira ────────────────────


class _Pyautogui(types.ModuleType):
    """Anota o que mandaram fazer."""

    class FailSafeException(Exception):
        pass

    def __init__(self):
        super().__init__("pyautogui")
        self.__spec__ = importlib.machinery.ModuleSpec("pyautogui", None)
        self.did = []

    def size(self):
        return (1920, 1080)

    def position(self):
        return (0, 0)

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        return lambda *a, **k: self.did.append((name, *a))


class _Pyperclip(types.ModuleType):
    def __init__(self):
        super().__init__("pyperclip")
        self.__spec__ = importlib.machinery.ModuleSpec("pyperclip", None)
        self.text, self.copied = "o que eu tinha copiado", []

    def paste(self):
        return self.text

    def copy(self, text):
        self.text = text
        self.copied.append(text)


class _Sounddevice(types.ModuleType):
    """Sem caixa de som e sem microfone."""

    class PortAudioError(Exception):
        pass

    def __init__(self):
        super().__init__("sounddevice")
        self.__spec__ = importlib.machinery.ModuleSpec("sounddevice", None)

    def query_devices(self, *a, **k):
        return []

    query_hostapis = query_devices

    def _none(self, *a, **k):
        raise self.PortAudioError("os testes não têm som")

    OutputStream = InputStream = RawOutputStream = RawInputStream = play = _none


sys.modules["sounddevice"] = _Sounddevice()
_mouse = sys.modules["pyautogui"] = _Pyautogui()
_clip = sys.modules["pyperclip"] = _Pyperclip()


# ── rede: só a própria máquina ────────────────────────────────────────────────

_connect = socket.socket.connect


def _local_only(self, address):
    host = address[0] if isinstance(address, tuple) else "local"
    if host not in ("127.0.0.1", "::1", "localhost", "local"):
        raise OSError(f"os testes não acessam a rede ({host})")
    return _connect(self, address)


socket.socket.connect = _local_only


# ── cada teste começa do zero ─────────────────────────────────────────────────

CONFIG = {
    "gemini_api_key": "chave-de-mentira",
    "os_system": "windows",
    "assistant_name": "JARVIS",
    "ui_color": "#00d4ff",
}


def _delete(f: Path) -> None:
    """No Windows, um arquivo que outra thread está lendo não pode ser apagado."""
    for _ in range(50):
        try:
            return f.unlink(missing_ok=True)
        except PermissionError:
            time.sleep(0.02)


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    from core import confirm, gestures, history, keys, pointer, toolbox
    from memory import memory_manager

    monkeypatch.chdir(ROOT)
    for f in [*(ROOT / "config").glob("*.json*"), *(ROOT / "memory").glob("*.json*")]:
        _delete(f)
    (ROOT / "config" / "api_keys.json").write_text(json.dumps(CONFIG), encoding="utf-8")
    _mouse.did.clear()
    _clip.__init__()
    monkeypatch.setattr(history, "_entries", None)
    monkeypatch.setattr(confirm, "_pending", None)
    monkeypatch.setattr(confirm, "_listeners", [])
    monkeypatch.setattr(toolbox, "_run", None)
    monkeypatch.setattr(toolbox, "_declarations", None)
    # No Windows de verdade isto apertaria teclas de verdade.
    monkeypatch.setattr(
        keys, "_type_unicode_windows",
        lambda text: (_mouse.did.append(("unicode", text)), (True, ""))[1])
    # E o controle por gestos moveria o mouse, ou ligaria a webcam.
    monkeypatch.setattr(pointer, "_send", lambda events: bool(_mouse.did.append(events)) or True)
    monkeypatch.setattr(pointer, "move", lambda x, y: _mouse.did.append(("move", x, y)))
    monkeypatch.setattr(gestures, "MODEL", ROOT / "models" / "nenhum.task")
    monkeypatch.setattr(gestures, "LOG", ROOT / "models" / "nenhum.log")
    monkeypatch.setattr(gestures, "_listeners", [])
    memory_manager.save_memory({})
    yield


@pytest.fixture
def root():
    return ROOT


@pytest.fixture
def mouse():
    return _mouse.did


@pytest.fixture
def clipboard():
    return _clip


@pytest.fixture
def screen():
    """Uma tela que mostra pedidos de confirmação e onde se aperta o botão."""
    from core import confirm

    class Screen:
        def __init__(self):
            self.shown, self.log = [], []

        def press(self, accepted, wait=True):
            """Aperta CONFIRMAR ou CANCELAR e espera o trabalho terminar."""
            import threading

            before = set(threading.enumerate())
            answered = confirm.resolve(accepted)
            if wait:
                for t in set(threading.enumerate()) - before:
                    if t.name.startswith("confirm-"):
                        t.join(20)
            return answered

    s = Screen()
    confirm.bind(lambda t, d: s.shown.append((t, d)), lambda: s.shown.append(None),
                 s.log.append)
    yield s
    confirm.bind(None, None)
