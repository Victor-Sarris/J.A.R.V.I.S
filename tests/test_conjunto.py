"""As peças ligadas: tudo carrega, e uma ferramenta passa pelo caminho inteiro."""

import asyncio
import re
import types as pytypes

import pytest

from core import confirm, history, toolbox


@pytest.fixture(scope="module")
def main_module():
    pytest.importorskip("google.genai")
    import main

    return main


class FakeUI:
    """Aceita qualquer coisa que o JARVIS peça à janela."""

    muted = False

    def __init__(self):
        self.log = []

    def write_log(self, text, *a):
        self.log.append(text)

    def __getattr__(self, name):
        return lambda *a, **k: None


@pytest.fixture
def jarvis(main_module):
    return main_module.JarvisLive(FakeUI())


def test_todas_as_ferramentas_carregam(jarvis):
    plugins = jarvis._plugin_registry._all_records
    assert [(p.file, p.error) for p in plugins if not p.valid] == []
    assert {"routines", "smart_home", "action_history", "obsidian", "phone"} <= {
        p.name for p in plugins}
    assert {"open_app", "computer_control", "code_helper", "dev_agent"} <= (
        jarvis._action_registry.names())


def test_nomes_que_o_gemini_aceita(jarvis):
    """Um nome repetido ou fora do formato derruba a conversa inteira ao conectar."""
    from main import TOOL_DECLARATIONS

    every = [*TOOL_DECLARATIONS, *jarvis._action_registry.get_tool_declarations(),
             *jarvis._plugin_registry.get_tool_declarations()]
    names = [t["name"] for t in every]
    assert len(names) == len(set(names))
    assert all(re.fullmatch(r"[A-Za-z_][\w.-]{0,63}", n) for n in names)

    from google.genai import types

    for tool in every:
        types.FunctionDeclaration(name=tool["name"], description=tool["description"],
                                  parameters=tool.get("parameters"))


def test_uma_acao_responde_e_fica_no_historico(jarvis):
    async def call():
        fc = pytypes.SimpleNamespace(id="1", name="routines", args={"action": "list"})
        answer = await jarvis._execute_tool(fc)
        await asyncio.sleep(0.2)
        return answer

    answer = asyncio.run(call())
    assert "modo trabalho" in answer.response["result"]
    assert history.entries()[0]["what"] == "Rotina"


def test_rotina_chama_as_ferramentas_de_verdade(jarvis, monkeypatch):
    ran = []
    record = jarvis._action_registry._actions["computer_settings"]
    monkeypatch.setattr(record, "handler", lambda parameters, **k: ran.append(parameters) or "ok")
    assert toolbox.run("computer_settings", {"action": "volume_set"}) == "ok"
    assert ran == [{"action": "volume_set"}] and "smart_home" in toolbox.tools()


def test_modelo_nao_consegue_confirmar_sozinho(jarvis, screen):
    """Não existe ferramenta que aperte o botão."""
    assert not any("confirm" in n for n in toolbox.tools())
    ran = []
    confirm.request("k", "x", "", lambda: ran.append(1) or "ok")
    jarvis._run_registered("computer_control", {"action": "wait", "seconds": 0, "confirmed": "yes"})
    assert ran == [] and confirm.current()
