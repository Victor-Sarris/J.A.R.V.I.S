"""Ler e escrever no Obsidian sem estragar nota nenhuma."""

import pytest

from core import undo


@pytest.fixture
def vault(tmp_path, monkeypatch):
    from plugins import obsidian as o

    v = tmp_path / "cofre"
    for folder in ("Privado", "A", ".obsidian"):
        (v / folder).mkdir(parents=True)
    (v / "Compras.md").write_bytes("# Compras\r\n- leite".encode())
    (v / "Privado" / "x.md").write_text("segredo guardado aqui", encoding="utf-8")
    (v / "A" / "dup.md").write_text("um", encoding="utf-8")
    (v / "dup.md").write_text("dois", encoding="utf-8")
    v_config = {"vault_path": str(v), "ignored": "Privado"}
    monkeypatch.setattr(o, "get_plugin_config", lambda name: v_config)
    return v, v_config, o


def _write(o, **k):
    return o.run({"action": "write", **k})


def test_acrescenta_no_fim_e_desfaz(vault):
    v, _, o = vault
    _write(o, title="compras", text="- café")
    assert (v / "Compras.md").read_bytes() == "# Compras\r\n- leite\r\n\r\n- café\r\n".encode()
    undo.undo_last()
    assert (v / "Compras.md").read_bytes() == "# Compras\r\n- leite".encode()


def test_cria_com_nome_que_o_windows_aceita(vault):
    v, _, o = vault
    assert "created=true" in _write(o, title="Ideia: app/novo?", text="voz no carro")
    assert [f.name for f in (v / "JARVIS").iterdir()] == ["Ideia app novo.md"]


def test_nao_desfaz_por_cima_do_que_a_pessoa_mudou(vault):
    v, _, o = vault
    _write(o, title="nova", text="a")
    (v / "JARVIS" / "nova.md").write_text("mudei à mão", encoding="utf-8")
    assert "não mexi" in undo.undo_last()
    assert (v / "JARVIS" / "nova.md").exists()


def test_anotacoes_rapidas(vault):
    v, _, o = vault
    _write(o, text="ligar pro João")
    _write(o, text="pagar luz")
    note = (v / "JARVIS" / "Anotações rápidas.md").read_text(encoding="utf-8")
    assert "João" in note and note.startswith("- ") and note.count("\n- ") == 1
    assert "pagar luz" in o.run({"action": "search", "query": "luz"})


def test_na_duvida_pergunta(vault):
    _, _, o = vault
    assert _write(o, title="dup", text="x").startswith("status=ask")
    assert _write(o, title="z").startswith("status=ask")


@pytest.mark.parametrize("folder", ["../fora", "Privado", ".obsidian"])
def test_nao_escreve_onde_nao_deve(vault, folder):
    v, config, o = vault
    config["new_folder"] = folder
    assert _write(o, title="q", text="x").startswith("status=failed")
    assert not (v.parent / "fora").exists()


def test_pasta_ignorada_nao_aparece_na_busca(vault):
    _, _, o = vault
    assert "guardado aqui" not in o.run({"action": "search", "query": "segredo"})
