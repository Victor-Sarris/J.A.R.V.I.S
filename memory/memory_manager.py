import json
import os
import re
import time
import unicodedata
from datetime import datetime
from threading import RLock
from pathlib import Path
import sys


def get_base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent.parent


BASE_DIR         = get_base_dir()
MEMORY_PATH      = BASE_DIR / "memory" / "long_term.json"
BACKUP_PATH      = BASE_DIR / "memory" / "long_term.json.bak"
# Reentrante: quem altera a memória segura a trava durante o ciclo inteiro
# (ler -> mudar -> gravar), e as funções de leitura/gravação pegam a mesma trava.
_lock            = RLock()
MAX_VALUE_LENGTH = 380

# ── Why there are two very different numbers here ────────────────────────────
#
# There used to be one: MEMORY_MAX_CHARS = 2200, applied to the whole store. It
# was a *storage* limit, and it existed only because the entire memory was
# pasted into the system prompt on every connect — so growing the memory grew
# every single request. When it filled, _trim_to_limit() deleted the oldest
# entries and printed one line to a console nobody reads. A memory described as
# "deeply remembers projects, preferences and personal context" was in practice
# two pages long, and quietly forgot your sister's name after a few weeks.
#
# Storage and prompt budget are now separate concerns:
#
#   MEMORY_MAX_CHARS  — a runaway guard, not a feature limit. Nothing normal
#                       reaches it; a bug writing in a loop does.
#   PROMPT_CORE_CHARS — what actually rides in the system prompt every session.
#                       Smaller than the old whole-memory dump, so sessions
#                       start *faster* than before, not slower.
#
# Everything above the core stays on disk and is fetched on demand by the
# recall_memory tool — see search_memory() and format_memory_for_prompt().
MEMORY_MAX_CHARS  = 200_000
PROMPT_CORE_CHARS = 900
PROMPT_INDEX_CHARS = 420
# Most entries any one category may contribute to the core block, so a person
# with forty stored preferences still gets their sister into the prompt.
PROMPT_MAX_PER_CATEGORY = 6

def _empty_memory() -> dict:
    return {
        "identity":      {},
        "preferences":   {},
        "projects":      {},
        "relationships": {},
        "wishes":        {},
        "notes":         {},
    }

# ── Leitura e gravação do arquivo ─────────────────────────────────────────────
#
# Antes, um long_term.json ilegível era lido como "memória vazia" — e o próximo
# fato salvo gravava esse vazio por cima de tudo. Uma queda de energia no meio
# de uma gravação bastava. Agora:
#
#   - a gravação é atômica: escreve num temporário e troca de uma vez
#   - a última versão boa fica em long_term.json.bak
#   - um arquivo corrompido é guardado, e o backup assume o lugar
#   - se o arquivo existe mas não pôde ser LIDO (antivírus, permissão), nada é
#     gravado: "não consegui ler" não é o mesmo que "não há nada"

def _notify(msg: str) -> None:
    print(f"[Memory] {msg}")
    if _trim_notifier:
        try:
            _trim_notifier(f"SYS: {msg}")
        except Exception:
            pass


def _read_bytes(path: Path) -> bytes:
    """Lê com algumas tentativas: no Windows outro processo pode segurar o
    arquivo por um instante. Levanta OSError se continuar inacessível."""
    for attempt in range(5):
        try:
            return path.read_bytes()
        except FileNotFoundError:
            raise
        except OSError:
            if attempt == 4:
                raise
            time.sleep(0.05 * (attempt + 1))
    raise OSError(f"could not read {path}")      # pragma: no cover


def _parse(raw: bytes) -> dict:
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("memory file is not a JSON object")
    return data


def _replace(src: Path, dst: Path) -> None:
    for attempt in range(5):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt == 4:
                raise
            time.sleep(0.05 * (attempt + 1))


def _write_atomic(path: Path, raw: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "wb") as f:
        f.write(raw)
        f.flush()
        os.fsync(f.fileno())
    _replace(tmp, path)


def _read_store() -> dict:
    """A memória em disco. Levanta OSError se ela existe e não pôde ser lida."""
    with _lock:
        try:
            raw = _read_bytes(MEMORY_PATH)
        except FileNotFoundError:
            return _empty_memory()
        try:
            data = _parse(raw)
        except ValueError as e:                  # inclui JSON e UTF-8 inválidos
            stamp   = datetime.now().strftime("%Y%m%d-%H%M%S")
            corrupt = MEMORY_PATH.with_name(f"{MEMORY_PATH.name}.corrupt-{stamp}")
            _write_atomic(corrupt, raw)
            try:
                backup = _read_bytes(BACKUP_PATH)
                data   = _parse(backup)
            except (FileNotFoundError, ValueError):
                _notify(f"Memory file was damaged ({e}) and there is no usable "
                        f"backup. The damaged copy was kept as {corrupt.name}.")
                data   = _empty_memory()
                backup = json.dumps(data).encode("utf-8")
            else:
                _notify("Memory file was damaged — restored from the backup. "
                        f"The damaged copy was kept as {corrupt.name}.")
            _write_atomic(MEMORY_PATH, backup)
        for key in _empty_memory():
            if key not in data:
                data[key] = {}
        return data


def _write_store(memory: dict, *, purge_backup: bool = False) -> None:
    """Grava a memória. `purge_backup` grava o mesmo conteúdo no backup — usado
    ao esquecer algo, para o valor apagado não sobreviver no .bak."""
    raw = json.dumps(memory, indent=2, ensure_ascii=False).encode("utf-8")
    with _lock:
        if purge_backup:
            _write_atomic(BACKUP_PATH, raw)
        else:
            try:
                previous = _read_bytes(MEMORY_PATH)
                _parse(previous)                 # só uma versão boa vira backup
            except (FileNotFoundError, ValueError):
                pass
            else:
                _write_atomic(BACKUP_PATH, previous)
        _write_atomic(MEMORY_PATH, raw)


def load_memory() -> dict:
    try:
        return _read_store()
    except OSError as e:
        print(f"[Memory] ⚠️ Could not read the memory file: {e}")
        return _empty_memory()


def set_section(name: str, value) -> None:
    """Troca uma seção inteira (ex.: 'monitors') sem perder o que outra thread
    gravou no resto do arquivo."""
    with _lock:
        memory = _read_store()
        memory[name] = value
        _write_store(memory)


# ── Segredos não entram na memória ────────────────────────────────────────────
#
# Tudo que está aqui fica em texto puro no disco e pode ir para o modelo, no
# prompt ou por recall_memory. O modelo decide sozinho o que salvar, então a
# recusa precisa estar aqui e não numa regra de prompt.

_SECRET_KEY_RE = re.compile(
    r"(?:^|_)(?:passwords?|passwd|pwd|passcode|passphrase|senhas?|pin|puk|cvv|cvc|"
    r"tokens?|secrets?|segredos?|credentials?|credencia(?:l|is)|otp|2fa|"
    r"api_?keys?|access_?keys?|private_?keys?|chave_(?:api|acesso|privada|secreta)|"
    r"seed_phrase|recovery_(?:codes?|phrase))(?:_|$)")
_SECRET_KEY_OK_RE = re.compile(r"(?:^|_)(?:manager|gerenciador|app)(?:_|$)")
_SECRET_VALUE_RE = re.compile(
    r"\b(?:password|passcode|passphrase|senha|pin|cvv|api key|token)\b"
    r"(?:\s+(?:for|of|da|do|de|to)\s+[^:=]{1,40}?)?\s*(?:[:=]|\bis\b|\bé\b)\s*\S+",
    re.IGNORECASE)
_TOKEN_SHAPE_RE = re.compile(
    r"\bsk-[A-Za-z0-9_-]{20,}|\bAIza[A-Za-z0-9_-]{30,}|\bgh[pousr]_[A-Za-z0-9]{30,}|"
    r"\bxox[abprs]-[A-Za-z0-9-]{20,}|\bAKIA[A-Z0-9]{16}\b|"
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----")


def looks_secret(key: str, value: str = "") -> bool:
    """Este par parece uma senha, chave ou código de acesso?"""
    k = re.sub(r"[^a-z0-9]+", "_", str(key or "").lower()).strip("_")
    if _SECRET_KEY_RE.search(k) and not _SECRET_KEY_OK_RE.search(k):
        return True
    v = str(value or "")
    return bool(_SECRET_VALUE_RE.search(v) or _TOKEN_SHAPE_RE.search(v))

def _all_entries(memory: dict) -> list[tuple]:
    entries = []
    for cat, items in memory.items():
        if not isinstance(items, dict):
            continue
        for key, entry in items.items():
            if isinstance(entry, dict) and "value" in entry:
                entries.append((cat, key, entry))
    return entries


# Set by main.py so a trim can reach the activity log. Deleting something a
# person told you and mentioning it only on stdout is how a memory loses trust.
_trim_notifier = None


def set_trim_notifier(fn) -> None:
    """Register a callable(str) that surfaces trims to the user."""
    global _trim_notifier
    _trim_notifier = fn


def _trim_to_limit(memory: dict) -> dict:
    if len(json.dumps(memory, ensure_ascii=False)) <= MEMORY_MAX_CHARS:
        return memory
    entries = _all_entries(memory)
    entries.sort(key=lambda t: t[2].get("updated", "0000-00-00"))
    dropped = []
    for cat, key, _ in entries:
        if len(json.dumps(memory, ensure_ascii=False)) <= MEMORY_MAX_CHARS:
            break
        del memory[cat][key]
        dropped.append(f"{cat}/{key}")
        print(f"[Memory] 🗑️  Trimmed {cat}/{key}")
    if dropped and _trim_notifier:
        try:
            _trim_notifier(
                f"SYS: Memory full — forgot {len(dropped)} oldest entries "
                f"({', '.join(dropped[:3])}{'…' if len(dropped) > 3 else ''})"
            )
        except Exception:
            pass
    return memory

def save_memory(memory: dict) -> None:
    if not isinstance(memory, dict):
        return
    memory = _trim_to_limit(memory)
    _write_store(memory)


def _truncate_value(val: str) -> str:
    if isinstance(val, str) and len(val) > MAX_VALUE_LENGTH:
        return val[:MAX_VALUE_LENGTH].rstrip() + "…"
    return val


def _recursive_update(target: dict, updates: dict) -> bool:
    changed = False
    for key, value in updates.items():
        if value is None:
            continue
        if isinstance(value, str) and not value.strip():
            continue
        if isinstance(value, dict) and "value" not in value:
            if key not in target or not isinstance(target[key], dict):
                target[key] = {}
                changed = True
            if _recursive_update(target[key], value):
                changed = True
        else:
            full_val = str(value["value"] if isinstance(value, dict) else value)
            if looks_secret(key, full_val):
                print(f"[Memory] 🔒 Refused to store '{key}': looks like a credential")
                continue
            new_val  = _truncate_value(full_val)
            entry    = {"value": new_val, "updated": datetime.now().strftime("%Y-%m-%d")}
            existing = target.get(key, {})
            if not isinstance(existing, dict) or existing.get("value") != new_val:
                target[key] = entry
                changed = True
    return changed


def update_memory(memory_update: dict) -> dict:
    if not isinstance(memory_update, dict) or not memory_update:
        return load_memory()
    with _lock:
        try:
            memory = _read_store()
        except OSError as e:
            _notify(f"Memory file is not readable right now, so nothing was saved: {e}")
            return _empty_memory()
        if _recursive_update(memory, memory_update):
            try:
                save_memory(memory)
            except OSError as e:
                _notify(f"Could not write the memory file, so nothing was saved: {e}")
                return _empty_memory()
            print(f"[Memory] 💾 Saved: {list(memory_update.keys())}")
    return memory

def _entry_value(entry) -> str:
    """Accept both the {'value': ..., 'updated': ...} shape and a bare string,
    because early versions of the store wrote plain strings."""
    if isinstance(entry, dict):
        return str(entry.get("value", "") or "").strip()
    return str(entry or "").strip()


def _pretty(key: str) -> str:
    return key.replace("_", " ").strip()


# Identity is always in the prompt; these categories compete for the remaining
# budget by recency.
_CATEGORY_LABELS = {
    "preferences":   "Preferences",
    "projects":      "Active projects / goals",
    "relationships": "People in their life",
    "wishes":        "Wishes / plans",
    "notes":         "Notes",
}



def _categories(memory: dict) -> list[str]:
    """The known categories, then any other the model made up along the way.
    Those used to be stored and then never mentioned again."""
    extra = [c for c, items in memory.items()
             if isinstance(items, dict) and c not in _CATEGORY_LABELS
             and c not in ("identity", "monitors")]
    return [*_CATEGORY_LABELS, *extra]


_IDENTITY_FIELDS = ["name", "age", "birthday", "city", "job",
                    "language", "school", "nationality"]


def format_memory_for_prompt(memory: dict | None) -> str:
    """Build the memory block that goes into the system prompt.

    This used to dump everything. It now sends three things:

      1. IDENTITY  - always, in full. It is small, and it is wrong for the
         assistant to have to look up your name.
      2. RECENT    - the most recently updated entries from every other
         category, up to PROMPT_CORE_CHARS. Recency is the cheapest useful
         relevance signal available without embeddings.
      3. AN INDEX  - the *keys* of everything else, values omitted.

    Point 3 is what makes recall work at all. A model cannot decide to look
    something up if it does not know the thing exists: with only points 1 and 2,
    "who is Ayse?" would get "I don't know" while ayse_sister sat on disk
    unread. The index costs a few hundred characters and turns recall from a
    gamble into a lookup.

    Net effect on latency: this block is SMALLER than the old full dump, so
    every session connects with fewer tokens. Occasionally the model spends one
    extra round trip on recall_memory - covered by the acknowledgment it
    already speaks before any slow step."""
    if not memory:
        return ""

    core_lines: list[str] = []

    # 1. Identity - always, in full
    identity = memory.get("identity", {}) or {}
    for field in _IDENTITY_FIELDS:
        val = _entry_value(identity.get(field))
        if not val:
            continue
        if field == "language":
            # Labelled as an observation, not a setting. A bare "Language:
            # English" line written months ago reads like a standing order and
            # was one of the reasons a Turkish question came back in English.
            core_lines.append(
                f"Has spoken to you in: {val} (an observation about the past — "
                f"always answer in the language of their CURRENT message)")
        else:
            core_lines.append(f"{field.title()}: {val}")
    for key, entry in identity.items():
        if key in _IDENTITY_FIELDS:
            continue
        val = _entry_value(entry)
        if val and not looks_secret(key, val):
            core_lines.append(f"{_pretty(key).title()}: {val}")

    # 2. Everything else, most recently updated first
    rest: list[tuple[str, str, str, str]] = []   # (updated, cat, key, value)
    categories = _categories(memory)
    for cat in categories:
        for key, entry in (memory.get(cat, {}) or {}).items():
            val = _entry_value(entry)
            if not val or looks_secret(key, val):
                continue
            updated = (entry.get("updated", "") if isinstance(entry, dict) else "") or "0000-00-00"
            rest.append((updated, cat, key, val))
    rest.sort(key=lambda t: t[0], reverse=True)

    used    = sum(len(l) + 1 for l in core_lines)
    shown: dict[str, list[str]] = {}
    overflow: dict[str, list[str]] = {}

    # Recency decides order, but no single category may take the whole budget.
    # Without the cap, someone with forty stored preferences gets a prompt that
    # is forty preferences and not one person's name — the categories that
    # matter most in conversation are also the ones that change least often, so
    # pure recency systematically buries them.
    per_cat_used: dict[str, int] = {}
    for _updated, cat, key, val in rest:
        line = f"  - {_pretty(key).title()}: {val}"
        if (per_cat_used.get(cat, 0) < PROMPT_MAX_PER_CATEGORY
                and used + len(line) + 1 <= PROMPT_CORE_CHARS):
            shown.setdefault(cat, []).append(line)
            per_cat_used[cat] = per_cat_used.get(cat, 0) + 1
            used += len(line) + 1
        else:
            overflow.setdefault(cat, []).append(_pretty(key))

    # The index is a table of contents, so it is interleaved across categories
    # rather than continuing in recency order. Sorted by recency it would list
    # twenty-four preferences before the first relationship, and the one entry
    # the index exists for — the old fact the model has no other way to know
    # about — would fall off the end.
    indexed: list[str] = []
    if overflow:
        cats  = [c for c in categories if overflow.get(c)]
        cursor = {c: 0 for c in cats}
        while cats:
            for cat in list(cats):
                i = cursor[cat]
                if i >= len(overflow[cat]):
                    cats.remove(cat)
                    continue
                indexed.append(overflow[cat][i])
                cursor[cat] = i + 1

    for cat in categories:
        label = _CATEGORY_LABELS.get(cat, _pretty(cat).title())
        if shown.get(cat):
            core_lines.append("")
            core_lines.append(f"{label}:")
            core_lines.extend(shown[cat])

    if not core_lines and not indexed:
        return ""

    out = [
        "[WHAT YOU KNOW ABOUT THIS PERSON — use naturally, never recite like a list]",
        *core_lines,
    ]

    # 3. The index of what is on disk but not in this prompt
    if indexed:
        budget, names = PROMPT_INDEX_CHARS, []
        for n in indexed:
            if budget - len(n) - 2 < 0:
                break
            names.append(n)
            budget -= len(n) + 2
        if names:
            out.append("")
            out.append(
                "[ALSO REMEMBERED — values not shown here. Call recall_memory "
                "with a keyword to read any of these before saying you do not know]"
            )
            out.append(", ".join(names)
                       + (f" (+{len(indexed) - len(names)} more)"
                          if len(indexed) > len(names) else ""))

    return "\n".join(out) + "\n"


# ── Recall ────────────────────────────────────────────────────────────────────

#
# Finding a fact by what it MEANS, without embeddings and without the network.
#
# Facts are stored in English and asked for in whatever the user speaks, and
# "música" shares no letters with favorite_music_band. Three things close that,
# in order of cost:
#
#   1. the model writes the query, so it is asked for synonyms in both languages
#      (see recall_memory in main.py). It already knows what is related to what;
#   2. a small table of everyday topics, for a query that arrives as one word;
#   3. when nothing matched well, the NAMES of everything stored come back, and
#      the model picks. That list is short, and it cannot miss.
#
# All local and well under a millisecond: recall costs one round trip, as before.

_TOPICS = [set(t.split()) for t in (
    "musica music band banda song songs cancao artist artista cantor cantora singer album playlist",
    "comida food prato dish restaurante restaurant cozinha cuisine lanche snack almoco lunch jantar dinner fome disliked",
    "bebida drink cafe coffee cha tea cerveja beer vinho wine suco juice",
    "filme filmes movie movies film serie series show cinema anime tv",
    "jogo jogos game games videogame gaming played jogar",
    "livro livros book books leitura reading autor author",
    "aniversario birthday nascimento born idade age",
    "familia family mae mother pai father irmao brother irma sister filho son filha daughter primo prima cousin avo grandmother grandfather tio tia uncle aunt",
    "namorada namorado girlfriend boyfriend esposa wife marido husband parceira parceiro partner casamento wedding relacionamento relationship",
    "amigo amiga amigos friend friends colega colleague",
    "trabalho work emprego job empresa company startup cargo role profissao profession chefe boss equipe time team",
    "escola school faculdade university college curso course formacao formado graduated degree estudo studies",
    "viagem travel trip viajar destino destination ferias vacation passagem flight",
    "casa home cidade city endereco address mora lives morar bairro neighborhood hometown natal",
    "animal pet pets cachorro dog gato cat bicho",
    "saude health exercicio exercise academia gym treino workout doenca illness alergia allergy remedio medicine medico doctor",
    "dinheiro money salario salary compra buy comprar purchase preco price desejo wish wishlist presente gift",
    "computador computer pc notebook laptop specs hardware modelo model",
    "projeto projetos project projects codigo code programa app sistema meta goal objetivo",
    "cor color colour favorita favorite preferida preferred gosto likes gosta",
    "esporte sport futebol soccer football clube club",
    "idioma lingua language ingles english nivel level",
    "nome name apelido nickname chama",
    "navegador browser papel wallpaper fundo",
    "medo fear terror horror odeia hates detesta dislikes",
)]


def _fold(text: str) -> str:
    text = unicodedata.normalize("NFKD", str(text))
    return "".join(c for c in text if not unicodedata.combining(c)).lower()


def _split(text: str) -> list[str]:
    return [w for w in re.split(r"[^a-z0-9]+", _fold(text)) if len(w) > 1]


def _same_word(a: str, b: str) -> bool:
    """Equal, or one is the other with an ending ('book' / 'books')."""
    if a == b:
        return True
    short, long = sorted((a, b), key=len)
    return len(short) >= 4 and long.startswith(short) and len(long) - len(short) <= 3


def _score(query_words: list[str], related: set[str], cat: str, key: str, value: str) -> int:
    in_key, in_val, in_cat = _split(_pretty(key)), _split(value), _split(cat)
    score = 0
    for w in query_words:
        score += 10 * any(_same_word(w, x) for x in in_key)
        score += 5 * any(_same_word(w, x) for x in in_val)
        score += 1 * any(_same_word(w, x) for x in in_cat)
    score += 4 * any(x in related for x in in_key)
    score += 1 * any(x in related for x in in_val)
    return score


def search_memory(query: str, limit: int = 8) -> str:
    """Find stored facts matching `query`. Backs the recall_memory tool.

    An empty query is treated as "show me everything you know", capped - the
    model asks that when the user says "what do you remember about me?"."""
    memory  = load_memory()
    words   = _split(query or "")
    related = set().union(*(t for t in _TOPICS if any(w in t for w in words))) - set(words)

    rows: list[tuple[int, str, str, str]] = []
    names: list[str] = []
    for cat, items in memory.items():
        if not isinstance(items, dict):
            continue                     # skip 'sessions', which is a list
        for key, entry in items.items():
            val = _entry_value(entry)
            if not val or looks_secret(key, val):
                continue
            names.append(_pretty(key))
            s = _score(words, related, cat, key, val) if words else 1
            if s > 0:
                rows.append((s, cat, key, val))

    if not names:
        return "I have not stored anything about this person yet."

    # Nothing hit a word that was asked for: show what there is by name, so the
    # model can see the one that means the same thing.
    index = ""
    if words and max((r[0] for r in rows), default=0) < 5:
        index = ("\nNames of everything stored: " + ", ".join(names)[:2500]
                 + "\nIf one of these could answer the question, call recall_memory "
                   "again with that name. Otherwise it is not stored.")
    if not rows:
        return f"No fact matches '{query}' directly." + index

    rows.sort(key=lambda r: (-r[0], r[2]))
    lines = [f"{cat}/{_pretty(key)}: {val}" for _s, cat, key, val in rows[:max(1, limit)]]
    head  = (f"Stored facts matching '{query}':" if query
             else "Everything currently stored:")
    more  = (f"\n(+{len(rows) - len(lines)} more — search with a narrower keyword)"
             if len(rows) > len(lines) else "")
    return head + "\n" + "\n".join(lines) + more + index


def all_entries_for_ui() -> list[dict]:
    """Flat list for the memory panel: what JARVIS knows, and when it learned it.
    Sorted newest first so the panel opens on what changed most recently."""
    memory = load_memory()
    rows = []
    for cat, items in memory.items():
        if not isinstance(items, dict):
            continue
        for key, entry in items.items():
            val = _entry_value(entry)
            if not val:
                continue
            rows.append({
                "category": cat,
                "key":      key,
                "value":    val,
                "updated":  (entry.get("updated", "") if isinstance(entry, dict) else ""),
            })
    rows.sort(key=lambda r: (r["updated"] or "0000-00-00"), reverse=True)
    return rows

def remember(key: str, value: str, category: str = "notes") -> str:
    valid = {"identity", "preferences", "projects", "relationships", "wishes", "notes"}
    if category not in valid:
        category = "notes"
    if looks_secret(key, value):
        return f"Not stored: {category}/{key} looks like a password or access key."
    update_memory({category: {key: {"value": value}}})
    return f"Remembered: {category}/{key} = {value}"


def forget(key: str, category: str = "notes") -> str:
    with _lock:
        try:
            memory = _read_store()
            cat    = memory.get(category, {})
            found  = key in cat
            if found:
                del cat[key]
                memory[category] = cat
                _write_store(memory, purge_backup=True)
        except OSError as e:
            _notify(f"Could not forget {category}/{key}: {e}")
            return f"Could not forget {category}/{key}: {e}"
        if found:
            return f"Forgotten: {category}/{key}"
    return f"Not found: {category}/{key}"


forget_memory = forget


# ── Session memory ─────────────────────────────────────────────────────────────

_SESSION_MAX = 3   # safety cap — in practice 0-1 entries after pop


def save_session_summary(summary: str, language: str = "") -> None:
    """Append a 1-2 sentence session summary to long_term.json['sessions']."""
    summary = (summary or "").strip()
    if not summary:
        return
    entry: dict = {
        "date":    datetime.now().strftime("%Y-%m-%d"),
        "summary": summary[:280],
    }
    if language:
        entry["language"] = language
    with _lock:
        memory   = _read_store()
        sessions = memory.get("sessions", [])
        if not isinstance(sessions, list):
            sessions = []
        sessions.append(entry)
        memory["sessions"] = sessions[-_SESSION_MAX:]
        _write_store(memory)
    print(f"[Memory] 📝 Session saved ({entry['date']}): {summary[:60]}…")


def pop_last_session() -> dict | None:
    """
    Return AND remove the most recent session entry.
    Calling this consumes the entry so it is never repeated in future briefings.
    """
    with _lock:
        if not MEMORY_PATH.exists():
            return None
        try:
            memory   = _read_store()
            sessions = memory.get("sessions", [])
            if not isinstance(sessions, list) or not sessions:
                return None
            entry = sessions.pop()          # remove the last entry
            memory["sessions"] = sessions
            _write_store(memory)
            return entry
        except Exception as e:
            print(f"[Memory] ⚠️ pop_last_session error: {e}")
            return None