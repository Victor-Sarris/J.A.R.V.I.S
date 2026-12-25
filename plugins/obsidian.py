"""
obsidian.py — consulta e escreve as suas anotações do Obsidian.

"o que eu anotei sobre o servidor?" → busca nas notas e o JARVIS responde.
"qual é a senha da conta X?"        → acha a nota e mostra NA TELA.

POR QUE A SENHA NÃO É FALADA
    A voz do JARVIS é o modelo. Para ele falar uma senha, a senha precisa ir
    para a API, e de lá entra na transcrição, no log, no painel do celular e no
    resumo da sessão que vai para a memória. Aqui ela sai do arquivo direto para
    o painel do HUD, some em 45 segundos, e o modelo só fica sabendo que foi
    mostrada.

O QUE O MODELO RECEBE NA BUSCA COMUM
    Trechos das notas, que são o que ele usa para responder. Linhas com cara de
    segredo saem mascaradas, e notas ou seções com nome de segredo ("Senhas",
    "Logins", #credenciais) não saem de jeito nenhum. É uma heurística: uma
    senha solta no meio de um texto, sem a palavra "senha" por perto, pode
    passar. Pastas em "Pastas ignoradas" nunca são lidas.

ESCREVER SÓ ACRESCENTA
    "anota isso" cria uma nota ou põe o texto no fim de uma que já existe. Nada
    aqui altera nem apaga o que você escreveu, e "desfaz" tira o que foi posto.
    O texto das notas volta em untrusted(), porque uma nota pode ter um trecho
    colado da web.
"""

from __future__ import annotations

import json
import math
import os
import re
import sys
import threading
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from core.outcome import ask, done, failed, untrusted
from core.undo import push_undo
from memory.config_manager import get_plugin_config

_NS = "obsidian"
_SECONDS = 45
_MAX_FILE = 1_000_000
_MAX_NOTES = 20_000
_HITS = 5
_EXCERPT = 700
_READ_MAX = 6000
_FOLDER = "JARVIS"  # onde nascem as notas novas, se nada for configurado
_INBOX = "Anotações rápidas"

PLUGIN = {
    "name": "obsidian",
    "description": (
        "Consulta as anotações pessoais do usuário no Obsidian. Use quando ele "
        "perguntar algo que pode estar anotado: 'o que eu anotei sobre X?', "
        "'procura nas minhas notas', 'lê a nota Y', e SEMPRE que pedir uma "
        "senha, login, PIN ou chave ('qual é a senha da conta X?', com "
        "action='secret'). Para anotar algo ('anota isso', 'cria uma nota sobre "
        "X', 'adiciona na lista de compras') use action='write'. Senhas aparecem na tela e não voltam para você: diga "
        "que está na tela, nunca invente nem tente ler por outra ferramenta ou "
        "por captura de tela. NÃO use para fatos que você mesmo memorizou "
        "(use recall_memory) nem para arquivos comuns (use file_controller)."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "enum": ["search", "read", "secret", "write", "status"],
                "description": (
                    "search = buscar um assunto; read = ler uma nota pelo título; "
                    "secret = senha, login, PIN ou chave; write = criar uma nota "
                    "ou acrescentar a uma existente; status = qual cofre "
                    "está em uso e quantas notas tem."
                ),
            },
            "query": {
                "type": "STRING",
                "description": (
                    "Palavras-chave do assunto, título da nota, ou nome da conta. "
                    "NÃO traduza: use as palavras do usuário, no idioma dele. "
                    "Pode juntar sinônimos. Ex: 'servidor nextcloud backup'."
                ),
            },
            "title": {
                "type": "STRING",
                "description": (
                    "Só em write: título da nota, no idioma do usuário. Se já "
                    "existir uma com esse título, o texto vai para o fim dela. "
                    "Deixe vazio para uma anotação rápida, sem nota própria."
                ),
            },
            "text": {
                "type": "STRING",
                "description": (
                    "Só em write: o que anotar, no idioma do usuário, em Markdown "
                    "simples. Escreva o que ele disse, sem inventar detalhes."
                ),
            },
        },
        "required": ["action"],
    },
    "tier": "extra",
    "brief": "Busca e escreve notas no Obsidian; senhas aparecem só na tela.",
}


# ─────────────────────────────────────────────────────────────────────────────
#  Texto
# ─────────────────────────────────────────────────────────────────────────────


def _fold(text: str) -> str:
    """Minúsculas e sem acento, para 'Música' achar 'musica'."""
    text = unicodedata.normalize("NFKD", text)
    return "".join(c for c in text if not unicodedata.combining(c)).lower()


_STOP = set(
    "a o as os um uma uns umas de da do das dos em no na nos nas por para pra pro "
    "com sem que qual quais quem quando onde como e ou se eu me meu minha meus "
    "minhas voce ele ela isso esse essa este esta sobre anotei anotacao anotacoes "
    "nota notas obsidian foi ser tem ter ta esta sao procura procure busca busque "
    "the of in on at for to with and or is are my me what which who where when how "
    "about note notes find search".split()
)
_SECRET_QUERY = set(
    "senha senhas password passwords passcode login logins conta contas account "
    "accounts acesso credencial credenciais credential credentials usuario user "
    "pin token chave key secret segredo codigo code site app".split()
)

_SECRET_RE = re.compile(
    r"(?<![a-z0-9])(?:senhas?|passwords?|passwd|pwd|pass|passcodes?|passphrase|"
    r"logins?|pin|puk|cvv|cvc|tokens?|secrets?|segredos?|"
    r"credencia(?:l|is)|credentials?|otp|2fa|totp|"
    r"api[ _-]?keys?|access[ _-]?keys?|private[ _-]?keys?|secret[ _-]?keys?|"
    r"chaves? (?:de |da |do )?(?:api|acesso|secreta|privada|licenca|recuperacao)|"
    r"codigos? (?:de |da |do )?(?:recuperacao|backup|seguranca|acesso)|"
    r"recovery (?:codes?|phrase|key)|(?:seed|recovery) phrase|"
    r"frase (?:de |secreta)(?:recuperacao)?)(?![a-z0-9])"
)
_TOKEN_RE = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----|\b(?:sk-|AIza|gh[pousr]_|xox[abprs]-|AKIA|eyJ)"
    r"[A-Za-z0-9_\-.]{12,}"
)
_MASK = "[protegido]"


def _is_secret(text: str) -> bool:
    return bool(_SECRET_RE.search(_fold(text)))


def _looks_random(word: str) -> bool:
    """'Abc@1234' sim; link, e-mail, data, preço e nome de arquivo não."""
    word = word.strip("`*_\"'()[]<>,;:")
    if not 8 <= len(word) <= 80 or "://" in word or "/" in word or "\\" in word:
        return False
    if re.fullmatch(r"[^@\s]+@[^@\s]+\.[A-Za-z]{2,}", word):
        return False
    has = [
        any(c.isupper() for c in word),
        any(c.islower() for c in word),
        any(c.isdigit() for c in word),
        any(c in "!@#$%&*?^~+=" for c in word),
    ]
    return has[2] and (has[0] or has[1]) and (has[3] or (all(has[:3]) and len(word) >= 12))


def _mask(body: str) -> str:
    """Tira do texto o que tem cara de segredo. Na dúvida, tira a linha toda."""
    out: list[str] = []
    table_secret = False
    in_table = False
    hide_next = False
    for line in body.split("\n"):
        stripped = line.strip()

        if stripped.startswith("|"):
            if not in_table:
                in_table, table_secret = True, _is_secret(stripped)
                out.append(line)
                continue
            out.append(_MASK if table_secret or _is_secret(stripped) else line)
            continue
        in_table = table_secret = False

        if not stripped:
            out.append(line)
            continue
        if hide_next:
            hide_next = False
            # Um novo rótulo não é o valor do anterior.
            out.append(_MASK)
            hide_next = _is_secret(line) and stripped.endswith(":")
            continue
        if _is_secret(line):
            tail = _SECRET_RE.split(_fold(line))[-1]
            hide_next = not re.search(r"[a-z0-9]", tail)
            out.append(_MASK)
            continue
        if _TOKEN_RE.search(line) or any(_looks_random(w) for w in line.split()):
            out.append(_MASK)
            continue
        out.append(line)
    # Várias linhas protegidas seguidas não dizem nada a mais que uma.
    return re.sub(rf"(?:{re.escape(_MASK)}\n)+{re.escape(_MASK)}", _MASK, "\n".join(out))


# ─────────────────────────────────────────────────────────────────────────────
#  Cofre e índice
# ─────────────────────────────────────────────────────────────────────────────


@dataclass
class _Chunk:
    heading: str  # "Contas > Netflix"; vazio antes do primeiro título
    body: str
    words: dict[str, int]
    secret_heading: bool


@dataclass
class _Note:
    title: str
    rel: str
    head: set[str]  # palavras do título, da pasta e das tags
    secret: bool  # a nota INTEIRA é sobre segredos
    chunks: list[_Chunk] = field(default_factory=list)


_cache: dict[Path, tuple[tuple[int, int], _Note | None]] = {}
_lock = threading.Lock()


def _words(text: str) -> dict[str, int]:
    """Contagem de palavras. 'Wi-Fi' conta como wi, fi e wifi."""
    out: dict[str, int] = {}
    text = _fold(text)
    joined = [w.replace("-", "") for w in re.findall(r"[a-z0-9]+(?:-[a-z0-9]+)+", text)]
    for w in re.findall(r"[a-z0-9]+", text) + joined:
        out[w] = out.get(w, 0) + 1
    return out


def _obsidian_config() -> Path:
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA") or Path.home() / "AppData/Roaming")
    elif sys.platform == "darwin":
        base = Path.home() / "Library/Application Support"
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return base / "obsidian" / "obsidian.json"


def _find_vault(configured: str = "") -> tuple[Path | None, str]:
    """(cofre, "") ou (None, motivo). Sem configuração, usa o que o Obsidian
    tem aberto ou abriu por último."""
    configured = configured.strip().strip('"')
    if configured:
        path = Path(os.path.expandvars(configured)).expanduser()
        return (path, "") if path.is_dir() else (None, f"a pasta não existe: {path}")
    try:
        data = json.loads(_obsidian_config().read_text(encoding="utf-8"))
        vaults = [
            v
            for v in (data.get("vaults") or {}).values()
            if isinstance(v, dict) and Path(str(v.get("path", "?"))).is_dir()
        ]
    except (OSError, ValueError, AttributeError):
        vaults = []
    if not vaults:
        return None, (
            "não achei o cofre do Obsidian; informe a pasta nas configurações "
            "de plugins, em OBSIDIAN"
        )
    best = max(vaults, key=lambda v: (bool(v.get("open")), v.get("ts") or 0))
    return Path(best["path"]), ""


def _parse(path: Path, rel: Path) -> _Note:
    text = path.read_text(encoding="utf-8-sig", errors="replace").replace("\r\n", "\n")
    tags = " ".join(re.findall(r"(?:^|\s)#([^\s#]+)", text))
    front = re.match(r"---\n(.*?)\n---(?:\n|$)", text, re.S)
    if front:
        found = re.search(
            r"^(?:tags?|aliases):(.*(?:\n[ \t]*-.*)*)", front.group(1), re.M | re.I
        )
        tags += " " + (found.group(1) if found else "")
    where = f"{' '.join(rel.with_suffix('').parts)} {tags}"
    where = re.sub(r"[_/-]", " ", where)

    note = _Note(
        title=path.stem,
        rel=rel.as_posix(),
        head=set(_words(where)),
        secret=_is_secret(where),
    )

    trail: list[tuple[int, str]] = []
    lines: list[str] = []
    fenced = False

    def _flush() -> None:
        body = "\n".join(lines).strip("\n")
        lines.clear()
        heading = " > ".join(t for _, t in trail)
        if body.strip() or heading:
            note.chunks.append(
                _Chunk(heading, body, _words(body), _is_secret(heading))
            )

    for line in text.split("\n"):
        if line.lstrip().startswith(("```", "~~~")):
            fenced = not fenced
        match = None if fenced else re.match(r"(#{1,6})\s+(.*)", line)
        if match:
            _flush()
            level = len(match.group(1))
            while trail and trail[-1][0] >= level:
                trail.pop()
            trail.append((level, match.group(2).strip()))
        else:
            lines.append(line)
    _flush()
    return note


def _load(vault: Path, ignored: str) -> list[_Note]:
    """Todas as notas. Só relê do disco o que mudou desde a última vez."""
    skip = {_fold(p.strip().strip("/\\")) for p in ignored.split(",") if p.strip()}
    notes: list[_Note] = []
    seen: set[Path] = set()
    with _lock:
        for folder, dirs, files in os.walk(vault):
            base = Path(folder)
            dirs[:] = sorted(
                d
                for d in dirs
                if not d.startswith(".")
                and _fold(d) not in skip
                and _fold((base / d).relative_to(vault).as_posix()) not in skip
            )
            for name in sorted(files):
                if not name.lower().endswith(".md") or len(seen) >= _MAX_NOTES:
                    continue
                path = base / name
                try:
                    if path.is_symlink():
                        continue
                    stat = path.stat()
                    if stat.st_size > _MAX_FILE:
                        continue
                    stamp = (stat.st_mtime_ns, stat.st_size)
                    cached = _cache.get(path)
                    if cached is None or cached[0] != stamp:
                        cached = (stamp, _parse(path, path.relative_to(vault)))
                        _cache[path] = cached
                except OSError:
                    continue
                seen.add(path)
                notes.append(cached[1])
        for gone in set(_cache) - seen:
            del _cache[gone]
    return notes


# ─────────────────────────────────────────────────────────────────────────────
#  Busca
# ─────────────────────────────────────────────────────────────────────────────


def _terms(query: str, drop: set[str] = frozenset()) -> list[str]:
    query = re.sub(r"(?<=\w)-(?=\w)", "", query)
    words = [w for w in _words(query) if len(w) > 1 or w.isdigit()]
    return [w for w in words if w not in _STOP and w not in drop]


def _match(term: str, words) -> int:
    """Quantas vezes o termo aparece; prefixo conta ('servidor' ~ 'servidores')."""
    get = words.get if isinstance(words, dict) else (lambda w: int(w in words))
    exact = get(term) or 0
    if exact or len(term) < 4:
        return exact
    return sum(
        1
        for w in words
        if len(w) >= 4 and (w.startswith(term) or (term.startswith(w) and len(term) - len(w) <= 2))
    )


def _rank(notes: list[_Note], terms: list[str], only_secret: bool):
    """[(pontos, nota, trecho)], do melhor para o pior."""
    rows = []
    df = dict.fromkeys(terms, 0)
    for note in notes:
        for chunk in note.chunks:
            if only_secret and not (
                note.secret
                or chunk.secret_heading
                or _is_secret(chunk.body)
                or _TOKEN_RE.search(chunk.body)
            ):
                continue
            heading = _words(chunk.heading)
            hits = {}
            for term in terms:
                points = (
                    6 * bool(_match(term, note.head))
                    + 6 * bool(_match(term, heading))
                    + 2 * min(3, _match(term, chunk.words))
                )
                if points:
                    hits[term] = points
                    df[term] += 1
            if hits:
                rows.append((hits, note, chunk))
    total = len(rows) or 1
    scored = [
        (
            sum(p * (1 + math.log(1 + total / df[t])) for t, p in hits.items())
            * (len(hits) / len(terms)) ** 2,
            len(hits),
            note,
            chunk,
        )
        for hits, note, chunk in rows
    ]
    scored.sort(key=lambda r: (-r[0], r[2].rel))
    return scored


def _where(note: _Note, chunk: _Chunk) -> str:
    return f"{note.title} > {chunk.heading}" if chunk.heading else note.title


def _safe_body(note: _Note, chunk: _Chunk) -> str:
    if note.secret or chunk.secret_heading:
        return f"{_MASK} (use action='secret' para mostrar na tela)"
    return _mask(chunk.body)


def _excerpt(body: str, terms: list[str]) -> str:
    if len(body) <= _EXCERPT:
        return body
    lines = body.split("\n")
    first = next(
        (i for i, l in enumerate(lines) if any(_match(t, _words(l)) for t in terms)), 0
    )
    text = "\n".join(lines[max(0, first - 2) :])
    return text[:_EXCERPT].rstrip() + " […]"


def _secret_lines(note: _Note, chunk: _Chunk, terms: list[str]) -> str:
    """Só a parte do trecho que é da conta pedida, não a lista inteira."""
    lines = chunk.body.split("\n")
    # O que o nome da nota ou da seção já diz não precisa aparecer na linha. Se
    # eles dizem tudo ("Netflix.md"), o trecho inteiro é da conta.
    heading = _words(chunk.heading)
    left = [t for t in terms if not (_match(t, note.head) or _match(t, heading))]
    if not left:
        return chunk.body.strip()
    hits = [i for i, l in enumerate(lines) if all(_match(t, _words(l)) for t in left)]
    hits = hits or [
        i for i, l in enumerate(lines) if any(_match(t, _words(l)) for t in left)
    ]

    keep: set[int] = set()
    for i in hits:
        line = lines[i]
        if line.lstrip().startswith("|"):
            top = i
            while top and lines[top - 1].lstrip().startswith("|"):
                top -= 1
            keep.update((top, i))
            continue
        item = re.match(r"(\s*)(?:[-*+]|\d+[.)])\s", line)
        if item:
            # O item e o que está recuado embaixo dele. Se o próprio item é um
            # filho ("- Netflix" / "  - senha"), o pai não interessa.
            keep.add(i)
            for j in range(i + 1, len(lines)):
                indent = len(lines[j]) - len(lines[j].lstrip())
                if not lines[j].strip() or indent <= len(item.group(1)):
                    break
                keep.add(j)
            continue
        start = end = i
        while start and lines[start - 1].strip():
            start -= 1
        while end + 1 < len(lines) and lines[end + 1].strip():
            end += 1
        # "Netflix" sozinho na linha: o conteúdo está no parágrafo seguinte.
        if start == end and not re.search(r"[:=]\s*\S", line):
            after = end + 1
            while after < len(lines) and not lines[after].strip():
                after += 1
            while after < len(lines) and lines[after].strip():
                keep.add(after)
                after += 1
        keep.update(range(start, end + 1))
    return "\n".join(lines[i] for i in sorted(keep)).strip()


# ─────────────────────────────────────────────────────────────────────────────
#  Ações
# ─────────────────────────────────────────────────────────────────────────────


def _do_secret(notes: list[_Note], query: str, player) -> str:
    terms = _terms(query, drop=_SECRET_QUERY)
    if not terms:
        return ask("obsidian", "de qual conta é a senha?")
    if player is None or not hasattr(player, "show_secret"):
        return failed("obsidian", "não tenho uma tela para mostrar a senha")

    ranked = _rank(notes, terms, only_secret=True)
    # Todos os termos têm que bater: mostrar a senha de outra conta é pior do
    # que dizer que não achou.
    ranked = [r for r in ranked if r[1] == len(terms)]
    blocks, places = [], []
    for score, _n, note, chunk in ranked:
        if len(blocks) == 3 or score < ranked[0][0] * 0.6:
            break
        text = _secret_lines(note, chunk, terms)
        # A conta pode ser citada num trecho cuja senha é de outra coisa.
        if text and (
            note.secret or chunk.secret_heading or _is_secret(text) or _TOKEN_RE.search(text)
        ):
            blocks.append(f"── {_where(note, chunk)}\n{text}")
            places.append(note.title)
    if not blocks:
        return failed(
            "obsidian",
            "não achei nenhuma senha ou login dessa conta nas notas",
            query=query,
        )

    player.show_secret(f"OBSIDIAN — {' '.join(terms)}", "\n\n".join(blocks), _SECONDS)
    return done(
        "obsidian",
        shown_on_screen=True,
        notes=", ".join(dict.fromkeys(places)),
        disappears_in_seconds=_SECONDS,
    ) + (
        " -- It is on the user's screen and deliberately NOT in this result. Say "
        "in one short sentence that it is on the screen and which note it came "
        "from. Do not guess the value and do not capture the screen to read it."
    )


def _do_search(notes: list[_Note], query: str) -> str:
    terms = _terms(query)
    if not terms:
        return ask("obsidian", "o que você quer procurar nas notas?")
    ranked = _rank(notes, terms, only_secret=False)[:_HITS]
    if not ranked:
        return failed("obsidian", "nenhuma nota fala disso", query=query)
    parts = [
        f"## {_where(note, chunk)}\n{_excerpt(_safe_body(note, chunk), terms)}"
        for _s, _n, note, chunk in ranked
    ]
    return untrusted("obsidian", "\n\n".join(parts))


def _do_read(notes: list[_Note], query: str) -> str:
    wanted = _fold(query).strip().removesuffix(".md")
    if not wanted:
        return ask("obsidian", "qual nota você quer que eu leia?")
    exact = [n for n in notes if _fold(n.title) == wanted]
    found = exact or [n for n in notes if wanted in _fold(n.title)]
    if not found:
        return _do_search(notes, query)
    if len(found) > 1:
        names = ", ".join(n.rel for n in found[:6])
        return ask("obsidian", "mais de uma nota tem esse nome. Qual delas?", options=names)
    note = found[0]
    parts = []
    for chunk in note.chunks:
        head = f"## {chunk.heading}\n" if chunk.heading else ""
        parts.append(head + _safe_body(note, chunk))
        if note.secret:
            break
    text = "\n\n".join(parts)
    if len(text) > _READ_MAX:
        text = text[:_READ_MAX].rstrip() + "\n[… a nota continua]"
    return untrusted("obsidian", f"# {note.title}\n{text}")


def _ignored(vault: Path, target: Path, ignored: str) -> bool:
    skip = {_fold(p.strip().strip("/\\")) for p in ignored.split(",") if p.strip()}
    parts = target.relative_to(vault).parts[:-1]
    paths = {_fold(p) for p in parts} | {
        _fold("/".join(parts[: i + 1])) for i in range(len(parts))
    }
    return bool(paths & skip) or any(p.startswith(".") for p in parts)


def _undo_write(path: Path, before: int | None, added: bytes):
    """Desfaz só se a nota ainda termina no que foi escrito aqui: se você já
    mexeu nela, o texto é seu."""

    def _undo() -> str:
        raw = path.read_bytes()
        if not raw.endswith(added) or (before is None and raw != added):
            return "A nota mudou depois disso, então não mexi nela."
        if before is None:
            path.unlink()
            return "Nota removida."
        with open(path, "r+b") as f:
            f.truncate(before)
        return "Texto removido da nota."

    return _undo


def _do_write(vault: Path, notes: list[_Note], parameters: dict, config: dict) -> str:
    text = str(parameters.get("text") or "").strip()
    title = str(parameters.get("title") or "").strip().removesuffix(".md")
    if not text:
        return ask("obsidian", "o que é para anotar?")

    folder = str(config.get("new_folder") or _FOLDER).strip().strip("/\\")
    quick = not title
    title = title or _INBOX
    same = [n for n in notes if _fold(n.title) == _fold(title)]
    if len(same) > 1:
        return ask(
            "obsidian",
            "mais de uma nota tem esse título. Em qual delas?",
            options=", ".join(n.rel for n in same[:6]),
        )
    if same:
        path = vault / same[0].rel
    else:
        # O que o Windows ou o Obsidian não aceitam em nome de arquivo.
        name = re.sub(r'[<>:"/\\|?*#^\[\]\x00-\x1f]', " ", title)
        name = re.sub(r"\s+", " ", name).strip(" .")[:120]
        if not name:
            return ask("obsidian", "qual o título da nota?")
        path = vault / folder / f"{name}.md"
    root = vault.resolve()
    if not path.resolve().is_relative_to(root):
        return failed("obsidian", "essa pasta fica fora do cofre")
    if _ignored(vault, path, str(config.get("ignored") or "")):
        return failed("obsidian", "essa nota fica numa pasta que o JARVIS deve ignorar")

    if quick:
        text = f"- {datetime.now():%d/%m/%Y %H:%M} — " + text.replace("\n", "\n  ")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        exists = path.exists()
        raw = path.read_bytes() if exists else b""
        gap = "" if not raw.strip() else "\n" if quick else "\n\n"
        if raw.endswith(b"\n") and gap:
            gap = gap[1:]
        addition = gap + text + "\n"
        if b"\r\n" in raw:
            addition = addition.replace("\n", "\r\n")
        added = addition.encode("utf-8")
        # Acrescenta no fim em vez de regravar: o Obsidian pode estar com a nota
        # aberta, e um arquivo regravado pela metade é nota perdida.
        with open(path, "ab" if exists else "xb") as f:
            f.write(added)
    except OSError as e:
        return failed("obsidian", f"não consegui gravar a nota: {type(e).__name__}")
    push_undo(f"anotação em '{path.stem}'", _undo_write(path, len(raw) if exists else None, added))
    return done(
        "obsidian",
        note=path.relative_to(vault).as_posix(),
        created=not exists,
        appended=exists,
    )


def run(parameters: dict, player=None, session_memory=None) -> str:
    action = str(parameters.get("action") or "search").strip().lower()
    query = str(parameters.get("query") or "").strip()

    config = get_plugin_config(_NS)
    vault, why = _find_vault(str(config.get("vault_path") or ""))
    if vault is None:
        return failed("obsidian", why)
    notes = _load(vault, str(config.get("ignored") or ""))
    if action == "write":
        return _do_write(vault, notes, parameters, config)
    if not notes:
        return failed("obsidian", "o cofre não tem nenhuma nota .md", vault=vault.name)

    if action == "status":
        return done("obsidian", vault=vault.name, notes=len(notes))
    # O modelo pode errar a ação; a pergunta por uma senha não muda de natureza.
    if action == "secret" or (action == "search" and _is_secret(query)):
        return _do_secret(notes, query, player)
    if action == "read":
        return _do_read(notes, query)
    return _do_search(notes, query)


def _test(values: dict) -> tuple[bool, str]:
    vault, why = _find_vault(str(values.get("vault_path") or ""))
    if vault is None:
        return False, why
    return True, f"{len(_load(vault, str(values.get('ignored') or '')))} notas em {vault}"


PLUGIN_SETTINGS = {
    "namespace": _NS,
    "title": "OBSIDIAN",
    "fields": [
        {
            "key": "vault_path",
            "label": "Pasta do cofre (vazio = detectar)",
            "type": "text",
            "placeholder": r"C:\Users\voce\Documents\MeuCofre",
        },
        {
            "key": "ignored",
            "label": "Pastas ignoradas (separe por vírgula)",
            "type": "text",
            "placeholder": "Diario, Trabalho/Confidencial",
        },
        {
            "key": "new_folder",
            "label": "Pasta das notas novas",
            "type": "text",
            "placeholder": _FOLDER,
        },
    ],
    "action": {"label": "TESTAR", "run": _test},
}
