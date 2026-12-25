"""
email_reader.py — Lê os e-mails em voz alta, sem abrir o Gmail.

"tem e-mail novo?", "lê o segundo", "o que a faculdade mandou essa semana?",
"qual o código que chegou no e-mail?"

SÓ LÊ
    A caixa é aberta em modo somente leitura (EXAMINE): o próprio servidor recusa
    qualquer mudança. Nada é enviado, apagado, movido nem marcado como lido.

COMO ENTRA
    IMAP com uma "senha de app" do Google: 16 letras que só servem para isso e
    que você cancela quando quiser, sem trocar a senha da conta. A senha normal
    nunca é usada; se alguém a colar aqui por engano, ela é apagada na hora.
    No Windows a senha de app fica cifrada (DPAPI): o arquivo de configuração
    copiado para outro computador, ou lido por outro usuário, não a revela.

O QUE CHEGA AO MODELO
    E-mail é o texto mais fácil de alguém mandar para dentro do JARVIS. Por isso:
      * vai marcado como conteúdo de fora, que o modelo lê e não obedece;
      * texto invisível é jogado fora — é onde se escondem ordens para uma IA;
      * link vira só o endereço do site: não há o que clicar, e um banco falso
        aparece com o domínio dele.
    O texto lido vai para o Gemini, como tudo que o JARVIS lê.

VELOCIDADE
    Só a biblioteca padrão. A conexão fica aberta uns minutos, então "lê o
    segundo" não faz login de novo. De cada mensagem vem só o começo: um anexo
    de 20 MB não é baixado para se ler três linhas.
"""

from __future__ import annotations

import base64
import email
import email.policy
import imaplib
import re
import socket
import ssl
import sys
import threading
import time
from datetime import datetime, timedelta
from email.header import decode_header, make_header
from email.utils import parseaddr, parsedate_to_datetime
from html.parser import HTMLParser
from urllib.parse import unquote

from core.outcome import ask, done, failed, untrusted
from memory.config_manager import get_plugin_config, save_plugin_config

_NS = "email"
_PASSWORDS_PAGE = "myaccount.google.com/apppasswords"
_WHERE = "⚙ → CONFIGURAÇÕES DO PLUGIN → E-MAIL"
_SETUP = (f"o e-mail ainda não foi configurado. Em {_WHERE}, coloque o endereço e uma "
          f"senha de app criada em {_PASSWORDS_PAGE}")

_LIST_BYTES = 40_000       # o começo de cada mensagem, na lista
_READ_BYTES = 300_000      # e quando é para ler uma inteira
_MORE_BYTES = 3_000_000    # se o texto não couber nisso (HTML enorme)
_READ_CHARS = 6_000
_KEEP_OPEN = 240           # s que a conexão espera por outra pergunta

PLUGIN = {
    "name": "email",
    "description": (
        "Lê os e-mails do usuário (Gmail) sem abrir o navegador. Use para 'tem "
        "e-mail novo?', 'lê meus e-mails', 'o que fulano me mandou?', 'chegou o "
        "código no e-mail?'. action='unread' lista os não lidos, 'search' procura, "
        "'read' lê um inteiro pelo número da última lista. Ao falar, diga quem "
        "mandou e o assunto em poucas palavras e ofereça ler inteiro; não leia "
        "endereços nem links. Só lê: não envia, não responde, não apaga e não "
        "marca como lido. Não guarde na memória o que ler aqui, a não ser que o "
        "usuário peça."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "enum": ["unread", "search", "read"],
                "description": "unread (padrão), search ou read.",
            },
            "number": {
                "type": "INTEGER",
                "description": (
                    "Em read: o número do e-mail na última lista (1 = o primeiro). "
                    "Sem número, lê o mais novo da caixa de entrada."
                ),
            },
            "query": {
                "type": "STRING",
                "description": "Em search: palavras do assunto ou do texto.",
            },
            "sender": {
                "type": "STRING",
                "description": "Em search: nome ou endereço de quem mandou.",
            },
            "days": {
                "type": "INTEGER",
                "description": "Só os dos últimos N dias (1 = desde ontem).",
            },
            "limit": {
                "type": "INTEGER",
                "description": "Quantos listar (padrão 6, máximo 15).",
            },
            "all_tabs": {
                "type": "BOOLEAN",
                "description": "Incluir Promoções, Social e Atualizações (padrão: só a Principal).",
            },
        },
        "required": [],
    },
    "behavior": "NON_BLOCKING",
    "scheduling": "WHEN_IDLE",
    "tier": "extra",
    "brief": "Lê os e-mails do usuário.",
}


class _Problem(Exception):
    """Algo que o usuário precisa saber, já escrito para ele."""


# ── conta ─────────────────────────────────────────────────────────────────────

_SEALED = "dpapi:"


def _seal(password: str) -> str:
    """Cifra com a conta do Windows. Fora dele, ou se falhar, devolve como veio."""
    if sys.platform != "win32":
        return password
    try:
        import win32crypt

        blob = win32crypt.CryptProtectData(password.encode(), None, None, None, None, 0)
        return _SEALED + base64.b64encode(blob).decode("ascii")
    except Exception as e:
        print(f"[email] senha guardada sem cifrar: {type(e).__name__}")
        return password


def _open_seal(stored: str) -> str:
    if not stored.startswith(_SEALED):
        return stored
    try:
        import win32crypt

        blob = base64.b64decode(stored[len(_SEALED):])
        return win32crypt.CryptUnprotectData(blob, None, None, None, 0)[1].decode()
    except Exception as e:
        raise _Problem("não consegui abrir a senha guardada (ela só vale neste usuário do "
                       f"Windows). Cole a senha de app de novo em {_WHERE}") from e


def _host(address: str, server: str) -> str:
    domain = address.rpartition("@")[2].lower()
    if server:
        return server
    if domain.split(".")[0] in ("outlook", "hotmail", "live", "msn"):
        raise _Problem("o Outlook/Hotmail não aceita senha de app; por enquanto só leio "
                       "Gmail e outros provedores com IMAP")
    return {
        "gmail.com": "imap.gmail.com", "googlemail.com": "imap.gmail.com",
        "yahoo.com": "imap.mail.yahoo.com", "yahoo.com.br": "imap.mail.yahoo.com",
        "icloud.com": "imap.mail.me.com",
    }.get(domain, f"imap.{domain}")


def _account() -> tuple[str, str, str]:
    """(endereço, senha, servidor). Cifra a senha na primeira vez que a vê."""
    config = get_plugin_config(_NS)
    address = str(config.get("address") or "").strip()
    stored = str(config.get("password") or "").strip()
    if not address or not stored:
        raise _Problem(_SETUP)
    if "@" not in address:
        raise _Problem(f"o endereço em {_WHERE} está incompleto: falta o @")
    host = _host(address, str(config.get("server") or "").strip())
    password = _open_seal(stored)
    if host == "imap.gmail.com":
        password = re.sub(r"\s", "", password)  # o Google mostra em grupos de quatro
        if not re.fullmatch(r"[A-Za-z]{16}", password):
            # Provavelmente a senha da conta, que não funciona e não deve ficar aqui.
            save_plugin_config(_NS, {"password": ""})
            raise _Problem(f"isso não é uma senha de app, então apaguei. São 16 letras, "
                           f"criadas em {_PASSWORDS_PAGE}; não use a senha da sua conta")
    if not stored.startswith(_SEALED):
        sealed = _seal(password)
        if sealed != stored:
            save_plugin_config(_NS, {"password": sealed})
    return address, password, host


# ── conexão ───────────────────────────────────────────────────────────────────

_lock = threading.Lock()
_box: imaplib.IMAP4 | None = None
_box_for: tuple = ()
_box_used = 0.0
_listed: list[tuple[str, str]] = []  # (pasta, UID) do que foi listado por último


def _connect(host: str) -> imaplib.IMAP4:
    # Sem o contexto, o imaplib aceitaria qualquer certificado.
    return imaplib.IMAP4_SSL(host, 993, ssl_context=ssl.create_default_context(), timeout=12)


def _close() -> None:
    global _box
    box, _box = _box, None
    if box is not None:
        try:
            box.shutdown()
        except Exception:
            pass


def _login(account: tuple[str, str, str]) -> imaplib.IMAP4:
    address, password, host = account
    box = _connect(host)
    try:
        box.login(address, password)
    except (imaplib.IMAP4.error, UnicodeError) as e:
        try:
            box.shutdown()
        except Exception:
            pass
        if isinstance(e, imaplib.IMAP4.abort):
            raise
        raise _Problem(
            "o e-mail recusou o login. A senha de app pode ter sido cancelada (trocar a senha "
            f"da conta cancela todas). Crie outra em {_PASSWORDS_PAGE} e cole em {_WHERE}"
            if host == "imap.gmail.com" else
            f"{host} recusou o login: confira o endereço e a senha em {_WHERE}") from e
    return box


def _with_box(work):
    """work(conexão), aproveitando a que estiver aberta. Uma conexão que o servidor
    já encerrou é trocada por outra, uma vez."""
    global _box, _box_for, _box_used
    account = _account()
    with _lock:
        if _box is not None and (_box_for != account or time.time() - _box_used > _KEEP_OPEN):
            _close()
        reused = _box is not None
        while True:
            try:
                if _box is None:
                    _box, _box_for = _login(account), account
                result = work(_box)
                _box_used = time.time()
                return result
            except (imaplib.IMAP4.abort, OSError) as e:
                _close()
                if reused:
                    reused = False
                    continue
                if isinstance(e, ssl.SSLCertVerificationError):
                    raise _Problem("o certificado do servidor de e-mail não confere; um "
                                   "antivírus ou a rede pode estar no meio") from e
                if isinstance(e, socket.gaierror):
                    raise _Problem("não achei o servidor de e-mail: sem internet, ou o "
                                   "endereço está errado") from e
                raise _Problem("o servidor de e-mail não respondeu") from e
            except imaplib.IMAP4.error as e:
                _close()
                print(f"[email] {e}")
                raise _Problem("o servidor de e-mail não entendeu o pedido") from e


def _is_gmail(box) -> bool:
    return "X-GM-EXT-1" in box.capabilities


def _open(box, folder: str) -> None:
    ok, _ = box.select(folder, readonly=True)
    if ok != "OK":
        raise imaplib.IMAP4.error(f"pasta {folder}")


def _everything(box) -> str:
    """"Todos os e-mails", que tem outro nome em cada idioma mas a mesma marca.
    INBOX se não houver, ou se a pessoa a escondeu do IMAP."""
    for line in box.list()[1] or []:
        if isinstance(line, bytes):
            found = re.match(rb'\(([^)]*)\) (?:"[^"]*"|NIL) (.+)$', line)
            if found and rb"\All" in found.group(1).split():
                return found.group(2).decode("ascii", "replace")
    return "INBOX"


def _search(box, *criteria: str, text: str = "") -> list[str]:
    """UIDs, do mais antigo para o mais novo. `text` completa o último critério e
    vai separado da linha de comando: aceita acento, e aspas não escapam dela."""
    if text:
        box.literal = text.encode("utf-8")
        criteria = ("CHARSET", "UTF-8", *criteria)
    ok, data = box.uid("SEARCH", *criteria)
    if ok != "OK":
        raise imaplib.IMAP4.error("busca recusada")
    return (data[0] or b"").decode("ascii", "replace").split() if data else []


def _fetch(box, uids: list[str], size: int, structure: bool = False) -> dict[str, dict]:
    """{UID: {"raw", "size", "structure"}}. PEEK: ler não marca como lido."""
    if not uids:
        return {}
    items = f"(UID RFC822.SIZE {'BODYSTRUCTURE ' if structure else ''}BODY.PEEK[]<0.{size}>)"
    ok, data = box.uid("FETCH", ",".join(uids), items)
    if ok != "OK":
        raise imaplib.IMAP4.error("leitura recusada")
    out: dict[str, dict] = {}
    fields, raw = "", None
    for part in data or []:
        if isinstance(part, tuple):
            # (campos até aqui, texto). O texto é a mensagem ou, às vezes, um nome
            # de anexo com acento no meio dos campos.
            fields += part[0].decode("utf-8", "replace") + " "
            if re.search(rb"BODY\[\](?:<0>)? \{\d+\}$", part[0]):
                raw = part[1]
            else:
                fields += '"' + part[1].decode("utf-8", "replace").replace('"', "") + '" '
            continue
        fields += (part or b"").decode("utf-8", "replace")
        uid, total = re.search(r"\bUID (\d+)", fields), re.search(r"RFC822\.SIZE (\d+)", fields)
        if uid and raw is not None:
            out[uid.group(1)] = {"raw": raw, "structure": fields,
                                 "size": int(total.group(1)) if total else len(raw)}
        fields, raw = "", None
    return out


# ── de mensagem para texto ────────────────────────────────────────────────────

# Caracteres que não aparecem na tela: enfeite de newsletter, ou texto escondido.
_INVISIBLE = re.compile("[\u00ad\u034f\u061c\u115f\u1160\u17b4\u17b5\u180e\u200b-\u200f"
                        "\u202a-\u202e\u2060-\u206f\u3164\ufeff\uffa0\U000e0000-\U000e0fff]")
_LINK = re.compile(r"\b(?:https?://|www\.)([^\s<>\"'()\[\]]+)", re.I)
_HIDDEN = re.compile(r"display\s*:\s*none|visibility\s*:\s*hidden|mso-hide\s*:\s*all|"
                     r"(?:font-size|max-height|opacity|line-height)\s*:\s*0(?:\.0+)?(?![.\d])", re.I)
# Onde começa a conversa anterior, que quem respondeu deixou embaixo.
_QUOTED = re.compile(
    r"^\s*(?:(?:Em|On|El|Le)\b.{4,160}?\b(?:escreveu|wrote|escribió|a écrit)\s*:\s*$|"
    r"-{2,}\s*(?:Mensagem original|Original Message)\b)", re.I | re.M | re.S)
_FORWARDED = re.compile(r"\s*(?:enc|fwd?|rv|tr)\s*:", re.I)
_VOID = {"br", "img", "hr", "meta", "input", "link", "col", "area", "base", "wbr", "source"}
_BLOCK = {"p", "div", "tr", "li", "table", "h1", "h2", "h3", "h4", "h5", "h6", "section",
          "blockquote", "ul", "ol", "article", "header", "footer"}


class _Html(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self._skip = ""  # a etiqueta escondida em que estamos
        self._depth = 0

    def handle_starttag(self, tag, attrs):
        if self._skip:
            self._depth += tag == self._skip
            return
        if tag in _VOID:
            self.out.append("\n" if tag in ("br", "hr") else "")
            return
        given = dict(attrs)
        if (tag in ("style", "script", "head", "title", "template") or "hidden" in given
                or _HIDDEN.search(given.get("style") or "")):
            self._skip, self._depth = tag, 1
        elif tag in _BLOCK:
            self.out.append("\n")
        elif tag == "td":
            self.out.append(" ")

    def handle_startendtag(self, tag, attrs):
        if not self._skip and tag in _VOID | _BLOCK:
            self.out.append("\n")

    def handle_endtag(self, tag):
        if self._skip:
            self._depth -= tag == self._skip
            if self._depth <= 0:
                self._skip = ""
        elif tag in _BLOCK:
            self.out.append("\n")

    def handle_data(self, data):
        if not self._skip:
            self.out.append(re.sub(r"\s+", " ", data))


def _site(match: re.Match) -> str:
    # Em https://banco.com@golpe.com/ o site é golpe.com: vale o que vem depois do @.
    place = re.split(r"[/?#\\]", match.group(1))[0]
    return f"[link: {place.rpartition('@')[2].split(':')[0][:60]}]"


def _clean(text: str) -> str:
    text = _INVISIBLE.sub("", text).replace("\xa0", " ").replace("\r", "")
    text = _LINK.sub(_site, text)
    lines = (re.sub(r"[ \t]+", " ", line).strip() for line in text.split("\n"))
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def _content(part) -> str:
    try:
        return str(part.get_content())
    except Exception:  # codificação inventada, ou a mensagem foi cortada no meio
        return (part.get_payload(decode=True) or b"").decode("utf-8", "replace")


def _body(message) -> str:
    """O texto que a pessoa escreveu, sem a conversa anterior citada embaixo."""
    def _part(kind: str) -> str:
        try:
            part = message.get_body(preferencelist=(kind,))
        except Exception:
            part = None
        return _content(part) if part is not None else ""

    text = _clean(_part("plain"))
    # Muita newsletter manda "abra no navegador" como texto, e o conteúdo no HTML.
    if len(text) < 60:
        parser = _Html()
        try:
            parser.feed(_part("html"))
            parser.close()
        except Exception as e:
            print(f"[email] HTML: {type(e).__name__}")
        page = _clean("".join(parser.out))
        text = page if len(page) > len(text) else text
    if _FORWARDED.match(_header(message, "Subject")):
        return text  # encaminhado: o que vem embaixo é o assunto do e-mail
    quoted = _QUOTED.search(text)
    if quoted and quoted.start() > 0:
        text = text[:quoted.start()]
    return "\n".join(x for x in text.split("\n") if not x.startswith(">")).strip()


def _header(message, name: str) -> str:
    try:
        value = str(message.get(name) or "")
    except Exception:
        value = ""
    return " ".join(_INVISIBLE.sub("", value).split())


def _sender(message) -> str:
    """"Nome (dominio.com)": o nome qualquer um inventa; o domínio, não."""
    name, address = parseaddr(_header(message, "From"))
    domain = address.rpartition("@")[2]
    name = name.strip(' "') or address.partition("@")[0]
    return f"{name[:60]} ({domain[:60]})" if domain else name[:60] or "remetente desconhecido"


def _when(message) -> str:
    try:
        at = parsedate_to_datetime(_header(message, "Date")).astimezone()
    except Exception:
        return "sem data"
    days = (datetime.now().astimezone().date() - at.date()).days
    day = {0: "hoje", 1: "ontem"}.get(days, at.strftime("%d/%m" if 0 <= days < 300 else "%d/%m/%Y"))
    return f"{day} às {at:%H:%M}"


def _attachments(structure: str) -> list[str]:
    names = []
    for raw in re.findall(r'"(?:FILE)?NAME\*?" (?:\{\d+\} )?"((?:[^"\\]|\\.)+)"', structure, re.I):
        try:
            name = str(make_header(decode_header(raw)))
        except Exception:
            name = raw
        if encoded := re.match(r"[\w-]+'[\w-]*'(.+)", name):  # UTF-8''Relat%C3%B3rio.pdf
            name = unquote(encoded.group(1))
        name = " ".join(_INVISIBLE.sub("", name).split())[:80]
        if name not in names:
            names.append(name)
    return names[:10]


def _parse(raw: bytes):
    return email.message_from_bytes(raw, policy=email.policy.default)


# ── ações ─────────────────────────────────────────────────────────────────────


def _number(value, default: int, low: int, high: int) -> int:
    try:
        return max(low, min(high, int(value)))
    except (TypeError, ValueError):
        return default


def _list(box, folder: str, uids: list[str], limit: int) -> str:
    """Os `limit` mais novos, numerados para o "lê o segundo"."""
    global _listed
    newest = uids[-limit:][::-1]
    got = _fetch(box, newest, _LIST_BYTES)
    shown = [uid for uid in newest if uid in got]
    _listed = [(folder, uid) for uid in shown]
    lines = []
    for n, uid in enumerate(shown, 1):
        message = _parse(got[uid]["raw"])
        start = " ".join(_body(message).split())
        lines.append(f"{n}. {_sender(message)} | {_when(message)} | "
                     f"{_header(message, 'Subject')[:150] or 'sem assunto'} | "
                     f"{start[:220]}{'…' if len(start) > 220 else ''}")
    return untrusted("email", "\n".join(lines))


def _unread(box, parameters: dict) -> str:
    _open(box, "INBOX")
    days = _number(parameters.get("days"), 0, 0, 3650)
    others = None
    if _is_gmail(box):
        base = "in:inbox is:unread" + (f" newer_than:{days}d" if days else "")
        uids = _search(box, "X-GM-RAW", text=base)
        if uids and parameters.get("all_tabs") is not True:
            main = _search(box, "X-GM-RAW", text=base + " category:primary")
            # Quem desligou as abas do Gmail não tem "Principal": aí vale tudo.
            if main or _search(box, "X-GM-RAW", text="in:inbox category:primary"):
                others = len(uids) - len(main)
                uids = main
    else:
        since = [] if not days else ["SINCE", _since(days)]
        uids = _search(box, "UNSEEN", *since)
    facts = {"unread": len(uids), "unread_in_other_tabs": others or None}
    if not uids:
        return done("email", **facts)
    limit = _number(parameters.get("limit"), 6, 1, 15)
    return done("email", **facts, showing=min(limit, len(uids))) + "\n" + _list(
        box, "INBOX", uids, limit)


def _since(days: int) -> str:
    # strftime("%b") sairia no idioma do Windows, e o IMAP só entende inglês.
    day = datetime.now() - timedelta(days=days)
    months = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
    return f"{day.day:02d}-{months[day.month - 1]}-{day.year}"


def _find(box, parameters: dict) -> str:
    query = " ".join(str(parameters.get("query") or "").split())[:200]
    sender = " ".join(str(parameters.get("sender") or "").split())[:100]
    days = _number(parameters.get("days"), 0, 0, 3650)
    if not query and not sender and not days:
        return ask("email", "procurar por quem ou por qual assunto?")
    if _is_gmail(box):
        folder = _everything(box)
        words = [query] if query else []
        if sender:
            words.append("from:(" + re.sub(r'[(){}"]', " ", sender) + ")")
        if days:
            words.append(f"newer_than:{days}d")
        _open(box, folder)
        uids = _search(box, "X-GM-RAW", text=" ".join(words))
    else:
        folder = "INBOX"
        _open(box, folder)
        since = ["SINCE", _since(days)] if days else []
        text = sender or query
        uids = (_search(box, *since, "FROM" if sender else "TEXT", text=text) if text
                else _search(box, *since))
    if not uids:
        return done("email", found=0)
    limit = _number(parameters.get("limit"), 6, 1, 15)
    return done("email", found=len(uids), showing=min(limit, len(uids)),
                order="do mais novo para o mais antigo") + "\n" + _list(box, folder, uids, limit)


def _newest(box) -> str:
    """O UID do e-mail mais novo da caixa de entrada, lido ou não."""
    if _is_gmail(box):
        uids = (_search(box, "X-GM-RAW", text="in:inbox category:primary")
                or _search(box, "X-GM-RAW", text="in:inbox"))
    else:
        uids = _search(box, "ALL")
    return uids[-1] if uids else ""


def _read(box, parameters: dict) -> str:
    number = _number(parameters.get("number"), 0, 0, 99) or None
    if number is None:
        folder = "INBOX"
        _open(box, folder)
        uid = _newest(box)
        if not uid:
            return done("email", note="a caixa de entrada está vazia")
    elif number > len(_listed):
        return ask("email", f"a última lista tem {len(_listed)} e-mail(s); qual deles?"
                   if _listed else "ainda não listei nenhum; quer que eu veja os novos?")
    else:
        folder, uid = _listed[number - 1]
        _open(box, folder)
    got = _fetch(box, [uid], _READ_BYTES, structure=True).get(uid)
    if not got:
        return failed("email", "esse e-mail não está mais lá")
    message = _parse(got["raw"])
    text = _body(message)
    if not text and got["size"] > _READ_BYTES:
        more = _fetch(box, [uid], _MORE_BYTES).get(uid)
        text = _body(_parse(more["raw"])) if more else ""
    files = _attachments(got["structure"])
    header = (f"De: {_sender(message)}\nQuando: {_when(message)}\n"
              f"Assunto: {_header(message, 'Subject')[:200] or 'sem assunto'}\n"
              + (f"Anexos: {', '.join(files)}\n" if files else ""))
    return (done("email", number=number, truncated=len(text) > _READ_CHARS or None)
            + "\n" + untrusted("email", header + "\n" + (
                text[:_READ_CHARS] or "(sem texto: só imagem ou anexo)")))


def run(parameters: dict, player=None, session_memory=None) -> str:
    action = str(parameters.get("action") or "unread").strip().lower()
    work = {"unread": _unread, "search": _find, "read": _read}.get(action)
    if work is None:
        return failed("email", f"não sei fazer '{action[:30]}': só leio e-mails")
    try:
        return _with_box(lambda box: work(box, parameters))
    except _Problem as e:
        return failed("email", str(e))


def _test(values: dict) -> tuple[bool, str]:
    try:
        def _count(box):
            _open(box, "INBOX")
            return len(_search(box, "UNSEEN"))

        return True, f"Conectado. {_with_box(_count)} não lidos na caixa de entrada."
    except _Problem as e:
        text = str(e)
        return False, text[0].upper() + text[1:] + "."


PLUGIN_SETTINGS = {
    "namespace": _NS,
    "title": "E-MAIL",
    "fields": [
        {"key": "address", "label": "Seu endereço", "type": "text",
         "placeholder": "voce@gmail.com"},
        {"key": "password", "label": "Senha de app (16 letras, não a da conta)",
         "type": "password", "placeholder": _PASSWORDS_PAGE},
        {"key": "server", "label": "Servidor IMAP (vazio = automático)", "type": "text",
         "placeholder": "imap.gmail.com"},
    ],
    "action": {"label": "TESTAR", "run": _test},
}
