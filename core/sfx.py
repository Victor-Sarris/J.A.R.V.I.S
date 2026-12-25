"""
core/sfx.py — os sons curtos da interface.

Sintetizados aqui, na hora: nada de arquivo de áudio, e nada gravado de lugar
nenhum. São três: a inicialização, um pedido de confirmação e a resposta a ele.

Tocar nunca espera nem falha para quem pediu. Vai numa thread, com um stream próprio
na saída que a pessoa escolheu, e qualquer erro de áudio só cancela o som.
"""

from __future__ import annotations

import threading

import numpy as np

RATE = 24_000
_LEVEL = 0.16
_busy = threading.Lock()


def _tone(freq: float, seconds: float, at: float, total: float, gain: float = 1.0,
          end_freq: float | None = None) -> np.ndarray:
    """Uma nota com ataque suave e cauda, posta em `at` segundos."""
    out = np.zeros(int(total * RATE))
    n = int(seconds * RATE)
    t = np.arange(n) / RATE
    glide = np.linspace(freq, end_freq or freq, n)
    phase = 2 * np.pi * np.cumsum(glide) / RATE
    wave = np.sin(phase) + 0.28 * np.sin(2 * phase) + 0.10 * np.sin(3 * phase)
    envelope = np.minimum(1, t / 0.012) * np.exp(-3.6 * t / seconds)
    start = int(at * RATE)
    piece = (wave * envelope * gain)[: len(out) - start]
    out[start : start + len(piece)] += piece
    return out


def _boot() -> np.ndarray:
    total = 2.4
    rise = _tone(70, 1.5, 0.0, total, 0.9, end_freq=210)
    notes = sum(_tone(f, 0.9, at, total, 0.5) for f, at in
                ((392.0, 0.55), (587.33, 0.85), (880.0, 1.15)))
    return rise + notes + _tone(1174.66, 1.0, 1.4, total, 0.28)


_SOUNDS = {
    "boot": _boot,
    "ask": lambda: _tone(587.33, 0.35, 0.0, 0.6, 0.8) + _tone(880.0, 0.4, 0.14, 0.6, 0.8),
    "yes": lambda: _tone(880.0, 0.3, 0.0, 0.5, 0.6) + _tone(1174.66, 0.35, 0.09, 0.5, 0.6),
}


def render(name: str) -> np.ndarray:
    """O som pronto, em int16. Separado de tocar para poder ser testado."""
    wave = _SOUNDS[name]()
    peak = float(np.abs(wave).max()) or 1.0
    return (wave / peak * _LEVEL * 32767).astype(np.int16)


def play(name: str) -> None:
    def _work():
        if not _busy.acquire(blocking=False):
            return  # um som por vez
        try:
            from memory.config_manager import get_output_device, get_sounds_enabled

            if not get_sounds_enabled():
                return
            import sounddevice as sd

            from core import audio_devices

            pcm = render(name).reshape(-1, 1)
            device = audio_devices.resolve(get_output_device(), "output")
            with sd.OutputStream(samplerate=RATE, channels=1, dtype="int16",
                                 device=device) as stream:
                stream.write(pcm)
        except Exception as e:
            print(f"[Sfx] {name}: {e}")
        finally:
            _busy.release()

    threading.Thread(target=_work, daemon=True, name=f"sfx-{name}").start()
