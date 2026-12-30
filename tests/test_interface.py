"""A janela, sem monitor: abertura, histórico, mini-Jarvis e configurações."""

import json
import time

import pytest

pytest.importorskip("PyQt6")
from PyQt6.QtCore import QEvent, QPoint, QPointF, Qt  # noqa: E402
from PyQt6.QtGui import QImage, QMouseEvent, QPainter  # noqa: E402
from PyQt6.QtTest import QTest  # noqa: E402

from core import confirm, history, sfx  # noqa: E402


@pytest.fixture(scope="module")
def app():
    from PyQt6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


@pytest.fixture
def ui(app, root, monkeypatch):
    import ui as module

    played = []
    monkeypatch.setattr(sfx, "play", played.append)
    (root / "config" / "api_keys.json").write_text(json.dumps(
        {"gemini_api_key": "x", "os_system": "windows", "hud_style": "core"}), "utf-8")
    j = module.JarvisUI("x")
    j.played = played
    j._win.resize(1000, 680)
    yield j
    j._win.close()
    app.processEvents()


def test_abertura_monta_e_acaba(ui):
    hud = ui._win.hud
    assert ui.played == ["boot"] and hud._holo.booting
    hud._boot_at -= 2
    QTest.qWait(200)
    assert [label for label, _ in hud._boot_lines][:2] == ["NÚCLEO HOLOGRÁFICO", "MEMÓRIA"]
    hud._boot_at -= 10
    hud._holo.skip_boot()
    QTest.qWait(150)
    assert hud._boot_lines is None and not hud._holo.booting


def test_historico_mostra_e_limpa(ui):
    history.record("open_app", {"app_name": "<b>Spotify</b>"}, "status=done")
    ui._win._open_history()
    view = ui._win._history_overlay._view
    assert "<b>Spotify</b>" in view.toPlainText()
    ui._win._history_overlay._clear()
    assert history.entries() == [] and "Nada registrado" in view.toPlainText()


def _click(widget, move=QPointF(0, 0)):
    left, none = Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton
    at = QPointF(50, 50)
    for kind, local, held in ((QEvent.Type.MouseButtonPress, at, left),
                              (QEvent.Type.MouseMove, at + move, left),
                              (QEvent.Type.MouseButtonRelease, at, none)):
        widget.event(QMouseEvent(kind, local, QPointF(widget.pos()) + local, left, held,
                                 Qt.KeyboardModifier.NoModifier))


def test_mini_jarvis(ui):
    win = ui._win
    win.showMinimized()
    QTest.qWait(150)
    mini = win._mini
    assert mini.isVisible() and mini._timer.isActive()
    start = mini.pos()
    _click(mini, QPointF(-80, -60))
    assert mini.pos() == start + QPoint(-80, -60) and win.isMinimized()  # arrastou
    _click(mini)
    QTest.qWait(100)
    assert not win.isMinimized() and not mini.isVisible()  # clicou
    assert not mini._timer.isActive()


def test_mini_avisa_quando_ha_pedido(ui):
    confirm.bind(ui.show_confirm, ui.hide_confirm)
    ui._win.showMinimized()
    confirm.request("k", "Desligar", "", lambda: "ok")
    QTest.qWait(150)
    assert ui._win._mini._needs_answer() and ui.played[-1] == "ask"
    confirm.resolve(False)
    QTest.qWait(100)
    assert not ui._win._mini._needs_answer()
    confirm.bind(None, None)


def test_mini_desligado_nao_aparece(ui):
    ui._win._toggle_mini()
    ui._win.showMinimized()
    QTest.qWait(100)
    assert ui._win._mini is None


def test_trocar_a_chave_nao_apaga_o_resto(ui, root):
    ui._win._toggle_mini()
    ui._win._on_setup_done("chave-nova", "windows")
    saved = json.loads((root / "config" / "api_keys.json").read_text("utf-8"))
    assert saved["gemini_api_key"] == "chave-nova" and saved["mini_enabled"] is False
    assert saved["hud_style"] == "core"


@pytest.mark.parametrize("name", ["boot", "ask", "yes"])
def test_sons_curtos_e_baixos(name):
    wave = sfx.render(name)
    assert 0.3 * sfx.RATE < len(wave) <= 2.5 * sfx.RATE
    assert 0 < abs(int(wave.max())) < 0.2 * 32767


def test_nucleo_desenha_rapido(app):
    """Um quadro cabe com folga nos 16 ms de 60 por segundo. O limite é largo de
    propósito: é para pegar algo dez vezes mais lento, não uma máquina ocupada."""
    from PyQt6.QtGui import QColor

    from core.holo_core import HoloCore

    core, image = HoloCore(), QImage(700, 700, QImage.Format.Format_ARGB32_Premultiplied)
    core.skip_boot()
    cyan, orange, dark = QColor("#00d4ff"), QColor("#ff6b00"), QColor("#00060a")
    began = time.perf_counter()
    for _ in range(40):
        core.step(0.016, 0.5, speaking=True, muted=False, state="SPEAKING")
        p = QPainter(image)
        core.paint(p, 350, 350, 300, cyan, orange, dark, 0.5, True, False, "SPEAKING")
        p.end()
    assert (time.perf_counter() - began) / 40 < 0.030


def test_gestos_abre_o_guia_e_liga_pelo_botao(ui, monkeypatch):
    from core import gestures

    asked = []
    monkeypatch.setattr(gestures, "begin", lambda practice: asked.append(practice) or "status=done")
    win = ui._win
    assert win._gesture_btn.text().endswith("OFF")
    win._gesture_btn.click()
    guide = win._gesture_guide
    assert guide.isVisible()
    from PyQt6.QtWidgets import QPushButton

    next(b for b in guide.findChildren(QPushButton) if b.text().startswith("TREINAR")).click()
    QTest.qWait(100)
    assert asked == [True] and not guide.isVisible()
    monkeypatch.setitem(gestures._state, "running", True)
    gestures._tell({"mode": "move", "on": True, "hand": None, "events": [["engaged"]]})
    QTest.qWait(50)
    assert win._gesture_btn.text().endswith("ON") and ui.played[-1] == "yes"
    gestures._tell({"running": False, "on": False, "events": []})
    QTest.qWait(50)
    assert win._gesture_btn.text().endswith("OFF") and not win._gesture_hud.reticle.isVisible()


def test_gestos_mostra_que_esta_ligando_e_por_que_nao_ligou(ui, monkeypatch):
    from core import gestures
    from core.outcome import failed

    win, stopped = ui._win, []
    monkeypatch.setitem(gestures._state, "starting", True)
    gestures._tell({})
    QTest.qWait(50)
    assert win._gesture_btn.text().endswith("LIGANDO…")
    monkeypatch.setattr(gestures, "stop", lambda: stopped.append(1))
    win._gesture_btn.click()  # desiste, em vez de ligar outra vez
    QTest.qWait(50)
    assert stopped == [1]
    lines = []
    win._log_sig.connect(lines.append)
    monkeypatch.setattr(gestures, "begin", lambda practice: failed("gesture_control", "a webcam sumiu"))
    win._start_gestures(True)
    QTest.qWait(100)
    assert lines[-1] == "SYS: Gestos: a webcam sumiu."
