"""O botão de confirmar, e o código escrito pela IA que espera por ele."""

import sys
import threading
import time

import pytest

from core import confirm, gemini, history


def _ask(ran, name="Desligar o PC", **k):
    return confirm.request("k", name, "detalhe", lambda: ran.append(name) or "ok", **k)


def test_nada_roda_antes_do_botao(screen):
    ran = []
    assert "[CONFIRMATION_PENDING]" in _ask(ran)
    assert ran == [] and screen.shown == [("Desligar o PC", "detalhe")]
    assert screen.press(True) and ran == ["Desligar o PC"]
    assert history.entries()[0]["what"] == "Confirmado: Desligar o PC"


def test_cancelar_nao_roda(screen):
    ran = []
    _ask(ran)
    assert screen.press(False) and ran == [] and screen.shown[-1] is None
    assert history.entries()[0]["what"] == "Cancelado: Desligar o PC"


def test_segundo_pedido_nao_toma_o_lugar_do_primeiro(screen):
    ran = []
    _ask(ran)
    assert _ask(ran, "Apagar tudo").startswith("[NOT DONE]")
    screen.press(True)
    assert ran == ["Desligar o PC"]


def test_vence_sozinho_e_some_da_tela(screen):
    ran, seen = [], []
    confirm.subscribe(seen.append)
    _ask(ran, seconds=0.2)
    assert seen[0]["title"] == "Desligar o PC"
    time.sleep(0.5)
    assert screen.shown[-1] is None and seen[-1] is None and confirm.current() is None
    assert not screen.press(True) and ran == []
    assert "[CONFIRMATION_PENDING]" in _ask(ran)  # e o próximo pedido funciona


def test_resposta_atrasada_de_outro_aparelho_nao_vale(screen):
    ran = []
    _ask(ran)
    old = confirm.current()["id"]
    screen.press(False)
    _ask(ran, "Outra coisa")
    assert not confirm.resolve(True, old) and ran == []


def test_so_o_primeiro_dos_dois_aparelhos_vale(screen):
    ran = []
    _ask(ran)
    code, answers = confirm.current()["id"], []
    both = [threading.Thread(target=lambda: answers.append(confirm.resolve(True, code)))
            for _ in range(8)]
    [t.start() for t in both], [t.join() for t in both]
    time.sleep(0.2)
    assert sorted(answers) == [False] * 7 + [True] and len(ran) == 1


def test_sem_interface_nao_faz():
    ran = []
    assert "have not done it" in _ask(ran) and ran == []


# ── projetos (dev_agent) ──────────────────────────────────────────────────────

PLAN = """{"project_name": "ola", "entry_point": "main.py",
 "files": [{"path": "util.py", "imports": []},
           {"path": "../../fora.py", "imports": []},
           {"path": "main.py", "imports": ["util"]}],
 "run_command": "python main.py", "dependencies": %s}"""


class _Reply:
    def __init__(self, text):
        self.text = text


@pytest.fixture
def agent(monkeypatch, tmp_path):
    from actions import dev_agent as d

    d.replies = []
    d.installed = []
    monkeypatch.setattr(d, "PROJECTS_DIR", tmp_path / "projetos")
    monkeypatch.setattr(d, "_open_vscode", lambda p: True)
    monkeypatch.setattr(d.time, "sleep", lambda s: None)
    monkeypatch.setattr(d, "_install_dependencies",
                        lambda deps, where: d.installed.append(list(deps)) or "ok")
    monkeypatch.setattr(gemini, "call", lambda *a, **k: _Reply(d.replies.pop(0)))
    return d


def test_projeto_so_roda_depois_do_botao(agent, screen, tmp_path):
    agent.replies = [PLAN % "[]", "X = 1", "ruim = 1",
                     "import util, pathlib\npathlib.Path('rodou').write_text(str(util.X))"]
    said = []
    out = agent.dev_agent({"description": "um teste"}, speak=said.append)
    ran = tmp_path / "projetos" / "ola" / "rodou"
    assert "NOTHING has been installed or run" in out and not ran.exists()
    assert not (tmp_path / "fora.py").exists()  # "../../fora.py" foi recusado
    screen.press(True)
    assert ran.read_text() == "1" and "is working" in said[-1]


def test_pacote_fora_da_lista_pergunta_de_novo(agent, screen):
    agent.replies = [PLAN % '["requests", "--index-url=http://mau", "git+https://x/y"]',
                     "X = 1", "ruim = 1", "import modulo_que_nao_existe"]
    agent.dev_agent({"description": "um teste"})
    title, detail = screen.shown[0]
    assert "Instala: requests." in detail
    screen.press(True)
    assert agent.installed == [["requests"]]
    assert "modulo-que-nao-existe" in screen.shown[-1][1]  # parado, esperando
    screen.press(False)
    assert agent.installed == [["requests"]]


def test_conserta_o_que_deu_erro(agent, screen, tmp_path):
    agent.replies = [PLAN % "[]", "X = 1", "ruim = 1", "1/0", "print('certo')"]
    said = []
    agent.dev_agent({"description": "um teste"}, speak=said.append)
    screen.press(True)
    assert "Built in 2 attempts" in said[-1]


# ── arquivos soltos (code_helper) ─────────────────────────────────────────────


def test_mesmo_arquivo_pergunta_uma_vez_so(screen, tmp_path):
    from actions import code_helper as c

    f = tmp_path / "a.py"
    f.write_text("print('oi')")
    run = lambda: c.code_helper({"action": "run", "file_path": str(f)})  # noqa: E731
    assert "[CONFIRMATION_PENDING]" in run()
    screen.press(True)
    assert "oi" in run()  # já aprovado, igual: roda direto
    f.write_text("print('outra coisa')")
    assert "[CONFIRMATION_PENDING]" in run()


def test_arquivo_trocado_enquanto_esperava_nao_roda(screen, tmp_path):
    from actions import code_helper as c

    f = tmp_path / "b.py"
    f.write_text("print(1)")
    c.code_helper({"action": "run", "file_path": str(f)})
    f.write_text("import pathlib; pathlib.Path('rodou').touch()")
    screen.press(True)
    assert not (tmp_path / "rodou").exists()


def test_codigo_criado_espera_o_botao(screen, tmp_path, monkeypatch):
    from actions import code_helper as c

    monkeypatch.setattr(gemini, "call", lambda *a, **k: _Reply(
        "import pathlib; pathlib.Path('feito').write_text('x'); print('ok')"))
    out = c.code_helper({"action": "build", "description": "x",
                         "output_path": str(tmp_path / "novo.py")})
    assert "NOT been run yet" in out and not (tmp_path / "feito").exists()
    screen.press(True)
    assert (tmp_path / "feito").exists()


def test_blender_espera_e_avisa_do_que_e_estranho(screen, tmp_path, monkeypatch):
    from plugins import blender_modeler as b

    ran = []
    monkeypatch.setattr(b, "_find_blender", lambda: "blender")
    monkeypatch.setattr(b, "_version", lambda exe: "4.5.1")
    monkeypatch.setattr(b, "_build", lambda *a: (ran.append(a) or "ok", ""))
    monkeypatch.setattr(b.gemini, "text", lambda *a, **k: "import bpy, os\nimport subprocess")
    b.run({"description": "um cubo"})
    assert ran == [] and "subprocess" in screen.shown[0][1]
    screen.press(True)
    assert len(ran) == 1


def test_python_sem_janela_nunca_roda_codigo(monkeypatch, tmp_path):
    from actions import code_helper, dev_agent

    for name in ("pythonw.exe", "python.exe"):
        (tmp_path / name).touch()
    monkeypatch.setattr(sys, "executable", str(tmp_path / "pythonw.exe"))
    assert code_helper._python().endswith("python.exe")
    assert dev_agent._python().endswith("python.exe")
