"""Rotinas por voz e o histórico do que foi feito."""

import json
from datetime import datetime

import pytest

from core import history, toolbox
from core.outcome import done, failed

TOOLS = [
    {"name": "open_app", "parameters": {"properties": {"app_name": {}},
                                        "required": ["app_name"]}},
    {"name": "computer_settings", "parameters": {"properties": {"action": {}, "value": {}},
                                                 "required": []}},
    {"name": "focus_mode", "parameters": {"properties": {"minutes": {}, "lower_volume": {}}}},
]


@pytest.fixture
def routines(monkeypatch):
    from plugins import routines as r

    r.ran = []
    r.answers = {}

    def tool(name, args):
        r.ran.append((name, args))
        return r.answers.get(name, done(name))

    monkeypatch.setattr(r.time, "sleep", lambda s: r.ran.append(("wait", s)))
    toolbox.bind(tool, lambda: TOOLS)
    return r


def test_as_de_fabrica_usam_ferramentas_que_existem(routines):
    """Contra as declarações de verdade: um parâmetro renomeado quebra aqui."""
    from core.action_loader import discover_actions
    from core.plugin_loader import discover_plugins
    from conftest import ROOT

    actions = discover_actions(actions_dir=ROOT / "actions", logger=lambda m: None)
    plugins = discover_plugins(ROOT / "plugins", set(), logger=lambda m: None)
    toolbox.bind(None, lambda: actions.get_tool_declarations()
                 + plugins.get_tool_declarations())
    for name, steps in routines._DEFAULTS.items():
        assert routines._check(steps)[1] == "", name


def test_criar_rodar_e_apagar(routines, root):
    steps = [{"tool": "open_app", "args": {"app_name": "Spotify"}},
             {"tool": "wait", "args": {"seconds": 3}},
             {"tool": "computer_settings", "args": {"action": "volume_set", "value": "60"}}]
    out = routines.run({"action": "save", "name": "Academia", "steps": json.dumps(steps)})
    assert out.startswith("status=done")
    assert routines.run({"action": "run", "name": "rotina academia"}).startswith("status=done")
    assert [n for n, _ in routines.ran] == ["open_app", "wait", "computer_settings"]
    assert [e.get("via") for e in history.entries()] == ["Academia"] * 2
    saved = json.loads((root / "config" / "routines.json").read_text(encoding="utf-8"))
    assert "modo trabalho" in saved  # criar uma não perde as outras
    routines.run({"action": "delete", "name": "academia"})
    assert routines.run({"action": "run", "name": "academia"}).startswith("status=failed")


@pytest.mark.parametrize("steps, why", [
    ("isto não é json", "JSON"), ("[]", "pelo menos um"),
    ('[{"tool":"formatar_pc"}]', "formatar_pc"),
    ('[{"tool":"open_app"}]', "app_name"),
    ('[{"tool":"open_app","args":{"app_name":"x","nome":"y"}}]', "nome"),
    ('[{"tool":"routines","args":{"action":"run"}}]', "outra"),
])
def test_passo_errado_e_recusado_ao_criar(routines, root, steps, why):
    out = routines.run({"action": "save", "name": "x", "steps": steps})
    assert out.startswith("status=failed") and why in out
    assert not (root / "config" / "routines.json").exists()


def test_um_passo_que_falha_nao_impede_os_outros(routines):
    routines.answers["computer_settings"] = failed("computer_settings", "sem som")
    out = routines.run({"action": "run", "name": "modo trabalho"})
    assert out.startswith("status=unverified") and "sem som" in out
    assert len(routines.ran) == 2


def test_arquivo_ilegivel_nao_e_sobrescrito(routines, root):
    f = root / "config" / "routines.json"
    f.write_text('{"minha": [', encoding="utf-8")
    out = routines.run({"action": "save", "name": "x", "steps": json.dumps(
        [{"tool": "open_app", "args": {"app_name": "y"}}])})
    assert "ilegível" in out and f.read_text(encoding="utf-8") == '{"minha": ['


# ── histórico ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("result, status", [
    ("status=done action=x", history.OK), ("status=started action=x", history.OK),
    ("status=failed action=x", history.FAIL), ("status=unverified action=x", history.UNSURE),
    ("status=ask action=x", history.WAIT), ("[CONFIRMATION_PENDING] I have put", history.WAIT),
    ("Volume set to 30.", history.OK), ("App not found: xpto", history.FAIL),
    ("Unknown tool: x", history.FAIL),
])
def test_se_deu_certo(result, status):
    history.record("open_app", {}, result)
    assert history.entries()[0]["status"] == status


def test_segredo_nao_vai_para_o_historico(root):
    history.record("send_message", {"text": "oi", "password": "hunter2"}, "ok")
    assert "hunter2" not in (root / "memory" / "action_history.jsonl").read_text("utf-8")


def test_perguntas_internas_nao_poluem():
    history.record("recall_memory", {"query": "x"}, "nada")
    assert history.entries() == []


def test_sobrevive_a_reinicio_e_linha_cortada(root, monkeypatch):
    history.record("open_app", {"app_name": "a"}, "ok")
    with open(root / "memory" / "action_history.jsonl", "a", encoding="utf-8") as f:
        f.write('{"at": 1, "wh')
    monkeypatch.setattr(history, "_entries", None)
    assert [e["what"] for e in history.entries()] == ["Abrir app"]


def test_nao_cresce_para_sempre(root):
    for i in range(1010):
        history.note(str(i), history.OK)
    lines = (root / "memory" / "action_history.jsonl").read_text("utf-8").splitlines()
    assert len(lines) < 1001 and history.entries(1)[0]["what"] == "1009"


def test_o_que_voce_fez_hoje():
    from plugins.history import run

    history.record("open_app", {"app_name": "Spotify"}, "ok")
    history._entries.append({"at": datetime(2020, 1, 1).timestamp(), "what": "Antiga",
                             "status": "fail", "detail": ""})
    today = run({})
    assert "Spotify" in today and "Antiga" not in today
    assert "Antiga" in run({"today": False, "only_problems": True})
