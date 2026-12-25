"""Digitar com acento, rolar a tela, e a tarefa que o JARVIS faz sozinho nela."""

import sys

import pytest

from core import keys


@pytest.fixture(params=["win32", "linux", "darwin"])
def system(request, monkeypatch):
    monkeypatch.setattr(sys, "platform", request.param)
    monkeypatch.setattr(keys.time, "sleep", lambda s: None)
    return request.param


def test_acento_nao_some(system, mouse, clipboard):
    assert keys.type_text("Ação às 9h, João!") == (True, "")
    if system == "win32":
        assert mouse == [("unicode", "Ação às 9h, João!")]
    else:
        assert clipboard.copied[0] == "Ação às 9h, João!"
        assert clipboard.text == "o que eu tinha copiado"  # devolvido


def test_texto_simples_e_varias_linhas(system, mouse):
    keys.type_text("oi tudo bem\r\n\r\nabc")
    assert mouse == [("write", "oi tudo bem"), ("press", "enter"), ("press", "enter"),
                     ("write", "abc")]


def test_emoji_vira_dois_pares(system):
    events = keys._unicode_events("á😀")
    assert len(events) == 6
    assert [e.u.ki.flags for e in events] == [4, 6] * 3


def test_rolagem_tem_o_tamanho_de_um_clique(system):
    unit = 120 if system == "win32" else 1
    assert keys.scroll_units("down", 3) == -3 * unit
    assert keys.scroll_units("up", 999) == 50 * unit
    assert keys.scroll_units("right", -2) == 2 * unit


def test_computer_control(system, mouse):
    from actions.computer_control import computer_control

    assert computer_control({"action": "type", "text": "café"}).startswith("Typed")
    computer_control({"action": "scroll", "direction": "down", "amount": 2})
    computer_control({"action": "scroll", "direction": "left", "amount": 2})
    computer_control({"action": "hotkey", "keys": "ctrl+s"})
    unit = 120 if system == "win32" else 1
    assert mouse[-3:] == [("scroll", -2 * unit), ("hscroll", -2 * unit),
                          ("hotkey", "ctrl", "s")]


# ── computer_use ──────────────────────────────────────────────────────────────


@pytest.fixture
def agent(monkeypatch):
    from plugins import computer_use as c

    c.steps = []
    monkeypatch.setattr(c.time, "sleep", lambda s: None)
    monkeypatch.setattr(c, "_screenshot", lambda: (b"png", (1920, 1080)))
    monkeypatch.setattr(c, "_to_part", lambda png: "imagem")
    monkeypatch.setattr(c.gemini, "as_json", lambda *a, **k: c.steps.pop(0))
    monkeypatch.setattr(c, "_geometry", (0, 0, 1.0, 1.0))
    return c


def test_dois_monitores(agent, monkeypatch):
    def screens(*boxes):
        return [dict(zip(("left", "top", "width", "height"), b)) for b in boxes]

    side_by_side = screens((-1920, 0, 3840, 1080), (0, 0, 1920, 1080), (-1920, 0, 1920, 1080))
    monkeypatch.setattr(agent, "_geometry", agent._measure(side_by_side))
    assert agent._to_click_coords(1920 + 100, 50) == (100, 50)
    assert agent._to_click_coords(10, 10) == (-1910, 10)


def test_termina_so_se_conferir(agent, mouse):
    agent.steps = [{"action": "click", "x": 5, "y": 6}, {"action": "done", "summary": "ok"},
                   {"verified": True, "reason": ""}]
    assert agent.run({"goal": "abrir"}).startswith("status=done")
    assert mouse == [("click",)]
    agent.steps = [{"action": "done"}, None]
    assert agent.run({"goal": "abrir"}).startswith("status=unverified")


def test_travado_pergunta(agent):
    agent.steps = [{"action": "click", "x": 5, "y": 6}] * 3
    assert agent.run({"goal": "abrir"}).startswith("status=ask")


def test_passo_perigoso_espera_o_botao(agent, screen, mouse, monkeypatch):
    monkeypatch.setattr(agent, "_active_window", lambda: (1, (0, 0, 10, 10)))
    monkeypatch.setattr(agent, "_restore_window", lambda w: True)
    agent.steps = [{"action": "key", "combo": "alt+f4"}, {"action": "done"},
                   {"verified": True}]
    assert "[CONFIRMATION_PENDING]" in agent.run({"goal": "fechar"})
    assert mouse == []
    screen.press(True)
    assert mouse == [("hotkey", "alt", "f4")]


def test_janela_mudou_nao_aperta(agent, screen, mouse, monkeypatch):
    monkeypatch.setattr(agent, "_active_window", lambda: (1, (0, 0, 10, 10)))
    monkeypatch.setattr(agent, "_restore_window", lambda w: False)
    agent.steps = [{"action": "click", "x": 1, "y": 1, "destructive": True}]
    agent.run({"goal": "apagar"})
    screen.press(True)
    assert mouse == []


def test_mouse_no_canto_para_tudo(agent, monkeypatch):
    import pyautogui

    def stop(*a, **k):
        raise pyautogui.FailSafeException

    monkeypatch.setattr(pyautogui, "click", stop, raising=False)
    agent.steps = [{"action": "click", "x": 1, "y": 1}, {"action": "click", "x": 2, "y": 2}]
    assert "interrompeu" in agent.run({"goal": "x"}) and len(agent.steps) == 1
