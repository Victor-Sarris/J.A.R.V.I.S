"""A memória: achar pelo assunto, não perder nada, não mostrar segredo."""

import json

import pytest

from memory import config_manager as config
from memory import memory_manager as memory

FACTS = {
    "preferences": {"favorite_music_band": "Bring Me the Horizon", "disliked_food": "okra",
                    "wishlist_book": "Dune", "dislike_horror_games": "yes"},
    "relationships": {"partner_name": "Marina", "friend_adriana": "close friend"},
    "notes": {"cat_behavior": "sleeps on the PC", "english_skill_level": "B1"},
    "wishes": {"travel_destination": "Japan"},
    "identity": {"birthday": "May 3"},
    "personal": {"personality": "curious"},
}


@pytest.fixture
def facts():
    memory.save_memory({c: {k: {"value": v, "updated": "2026-12-01"} for k, v in items.items()}
                        for c, items in FACTS.items()})


@pytest.mark.parametrize("query, expected", [
    ("música", "Horizon"), ("banda", "Horizon"), ("comida que não gosto", "okra"),
    ("namorada", "Marina"), ("gato", "sleeps"), ("viagem", "Japan"),
    ("aniversário", "May 3"), ("livro", "Dune"), ("Adriana", "close friend"),
    ("nível de inglês", "B1"), ("medo", "horror"), ("birthday", "May 3"),
])
def test_acha_pelo_assunto_em_portugues(facts, query, expected):
    assert expected.lower() in memory.search_memory(query).lower()


def test_quando_nao_acha_diz_o_que_existe(facts):
    found = memory.search_memory("astronomia")
    assert "favorite music band" in found and "Horizon" not in found


def test_categoria_inventada_entra_na_conversa(facts):
    assert "curious" in memory.format_memory_for_prompt(memory.load_memory())


def test_arquivo_estragado_volta_da_copia(facts):
    memory.remember("cor", "azul")  # a gravação guarda a versão anterior
    memory.MEMORY_PATH.write_text('{"identity": {"nam', encoding="utf-8")
    assert "Marina" in json.dumps(memory.load_memory())


def test_lembrar_e_esquecer(facts):
    memory.remember("carro", "Gol 2010")
    assert "Gol 2010" in memory.search_memory("carro")
    memory.forget("carro")
    assert "Gol 2010" not in memory.search_memory("carro")
    # esquecer é esquecer: nem na cópia de segurança
    for f in memory.MEMORY_PATH.parent.glob("long_term.json*"):
        assert "Gol 2010" not in f.read_text(encoding="utf-8")


# ── configurações ─────────────────────────────────────────────────────────────


def _saved():
    return json.loads(config.CONFIG_FILE.read_text(encoding="utf-8"))


def test_mudar_uma_opcao_nao_mexe_nas_outras():
    before = _saved()
    config.save_mini_enabled(False)
    config.save_sounds_enabled(False)
    config.save_plugin_config("obsidian", {"vault_path": "C:/x"})
    after = _saved()
    assert before.items() <= after.items()
    assert not config.get_mini_enabled() and not config.get_sounds_enabled()


def test_arquivo_ocupado_nao_apaga_a_chave(monkeypatch):
    before = config.CONFIG_FILE.read_text(encoding="utf-8")
    real = type(config.CONFIG_FILE).read_text

    def busy(self, *a, **k):
        if self == config.CONFIG_FILE:
            raise PermissionError("o antivírus está usando")
        return real(self, *a, **k)

    monkeypatch.setattr(type(config.CONFIG_FILE), "read_text", busy)
    monkeypatch.setattr(config.time, "sleep", lambda s: None)
    config.save_voice("Charon")
    monkeypatch.undo()
    assert config.CONFIG_FILE.read_text(encoding="utf-8") == before


def test_arquivo_estragado_fica_guardado():
    config.CONFIG_FILE.write_text('{"gemini_api_key": "minha', encoding="utf-8")
    config.save_mini_enabled(False)
    kept = config.CONFIG_FILE.with_name("api_keys.damaged.json")
    assert "minha" in kept.read_text(encoding="utf-8")
    assert _saved() == {"mini_enabled": False}


def test_posicao_do_mini():
    assert config.get_mini_position() is None
    config.save_mini_position(-300, 40)
    assert config.get_mini_position() == (-300, 40)
