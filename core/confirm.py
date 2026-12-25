"""
core/confirm.py — a confirmation the model cannot forge.

THE PROBLEM WITH THE OLD GATE
    computer_settings guarded shutdown and restart like this:

        confirmed = str(params.get("confirmed", "")).lower()
        if confirmed not in ("yes", "true", "1", "confirm"):
            return "Please confirm by calling again with confirmed=yes."

    `confirmed` is a tool parameter, which means the *model* writes it. Nothing
    stops it from sending confirmed=yes on the first call, and nothing checks
    that a human was ever involved. It is a convention, not a gate — and its
    coverage was two actions, so deleting files and switching off the WiFi the
    assistant is talking over went through with no gate at all.

THE DESIGN HERE
    The confirmation token is issued by the *interface*, never by the model:

      1. An action calls `request(...)` with a callable that does the real work.
      2. This module hands the UI a banner with CONFIRM / CANCEL and returns
         IMMEDIATELY with a sentence for the model to say out loud.
      3. If — and only if — the user presses CONFIRM, the UI calls `resolve()`,
         which runs the stored callable off the Qt thread.

    The same request also reaches a paired phone (dashboard/server.py), where
    it is answered with the phone's own fingerprint or PIN. Same gate, second
    door: whichever answers first wins, and the model can open neither.

    Nothing blocks. The model keeps talking while the banner is up, so this
    costs no latency at all; in fact it is cheaper than the old gate, which
    burned two tool round trips (reject, then re-call) on every shutdown.

WHAT BELONGS HERE AND WHAT DOES NOT
    Only genuinely irreversible things. Anything that can be reversed should be
    done at once and pushed onto core/undo.py instead — undo is faster than a
    question, and an assistant that asks before every action is one nobody uses.
"""

from __future__ import annotations

import secrets
import threading
import time
from dataclasses import dataclass
from typing import Callable, Optional

# A pending confirmation is abandoned after this long. Chosen to outlast a
# normal "hang on, let me look at the screen" pause without leaving a live
# shutdown button sitting on the HUD for the rest of the day.
TIMEOUT_SECONDS = 90.0


@dataclass
class _Pending:
    key:     str
    title:   str
    detail:  str
    run:     Callable[[], str]
    at:      float
    seconds: float
    id:      str

    def expired(self) -> bool:
        return time.monotonic() - self.at > self.seconds


_pending: Optional[_Pending] = None
_lock = threading.Lock()

# Set once at startup by main.py. Signature: (title, detail) -> None for show,
# and () -> None for hide. Both are marshalled onto the Qt thread by the UI.
_show_cb: Optional[Callable[[str, str], None]] = None
_hide_cb: Optional[Callable[[], None]] = None
_log_cb:  Optional[Callable[[str], None]] = None

# Other places a request is shown. on_change(dict) when one appears, on_change(None)
# when it is gone — answered, cancelled or expired. Called from any thread.
_listeners: list[Callable[[Optional[dict]], None]] = []


def bind(show, hide, log=None) -> None:
    """Wire this module to the HUD. Called once from main.py at startup."""
    global _show_cb, _hide_cb, _log_cb
    _show_cb, _hide_cb, _log_cb = show, hide, log


def subscribe(on_change: Callable[[Optional[dict]], None]) -> None:
    """Tell `on_change` about every request too. See _listeners."""
    _listeners.append(on_change)


def _announce(p: Optional[_Pending]) -> None:
    info = None if p is None else {
        "id": p.id, "title": p.title, "detail": p.detail,
        "seconds": max(1, int(p.seconds - (time.monotonic() - p.at))),
    }
    for fn in list(_listeners):
        try:
            fn(info)
        except Exception as e:
            print(f"[Confirm] listener failed: {e}")


def current() -> Optional[dict]:
    """The request waiting right now, for something that connects late."""
    with _lock:
        p = _pending
    if p is None or p.expired():
        return None
    return {"id": p.id, "title": p.title, "detail": p.detail,
            "seconds": max(1, int(p.seconds - (time.monotonic() - p.at)))}


def _log(msg: str) -> None:
    if _log_cb:
        try:
            _log_cb(msg)
        except Exception:
            pass


def request(key: str, title: str, detail: str, run: Callable[[], str],
            seconds: float = TIMEOUT_SECONDS) -> str:
    """Park an irreversible action behind the on-screen gate.

    Returns the sentence the tool should hand back to the model — phrased as an
    instruction so the assistant asks the user out loud in their own language,
    rather than reading an English string verbatim.

    `seconds` is how long the button stays up. Raise it when there is something
    to read before answering."""
    global _pending

    if _show_cb is None:
        # No interface bound (headless, or a very early call). Refuse rather
        # than silently performing something irreversible.
        return (f"I cannot confirm '{title}' right now because the interface is "
                f"not available, so I have not done it.")

    with _lock:
        if _pending is not None and not _pending.expired():
            # Replacing it would leave a button on screen whose label no longer
            # matches what pressing it does.
            return (f"[NOT DONE] Another confirmation is already waiting on screen "
                    f"({_pending.title}). The user has to answer that one first.")
        p = _pending = _Pending(key=key, title=title, detail=detail, run=run,
                                at=time.monotonic(), seconds=float(seconds),
                                id=secrets.token_urlsafe(9))

    try:
        _show_cb(title, detail)
    except Exception as e:
        with _lock:
            _pending = None
        return f"Could not ask for confirmation: {e}. Nothing was done."

    _announce(p)
    timer = threading.Timer(p.seconds, _expire, args=(p.id,))
    timer.daemon = True
    timer.start()

    _log(f"SYS: Awaiting confirmation — {title}")
    return (
        f"[CONFIRMATION_PENDING] I have put a confirmation on screen for: {title}. "
        f"Say ONE short sentence in the user's own language telling them you need "
        f"them to confirm it on the HUD before you do it. Do not claim it is done."
    )


def _record(p: _Pending, what: str, status: Optional[str], result: str = "") -> None:
    from core import history
    history.note(f"{what}: {p.title}", status or history._status(result),
                 " ".join(result.split())[:200])


def _hide() -> None:
    if _hide_cb:
        try:
            _hide_cb()
        except Exception:
            pass
    _announce(None)


def _expire(pending_id: str) -> None:
    """Take the button down once its time is up. It used to stay on screen,
    looking alive, and only say it had expired when somebody pressed it."""
    global _pending
    with _lock:
        if _pending is None or _pending.id != pending_id:
            return
        p, _pending = _pending, None
    _hide()
    _log(f"SYS: Confirmation expired — {p.title}")


def resolve(accepted: bool, pending_id: str = "") -> bool:
    """Called by the UI when the user presses CONFIRM or CANCEL. True when that
    answered a live request.

    `pending_id` is what a remote screen must pass: by the time its answer
    arrives, the button on the desktop may already belong to something else.

    Runs the stored callable on a worker thread — this is invoked from the Qt
    thread, and shutting the machine down from inside a button handler would
    freeze the interface on its way out."""
    global _pending

    with _lock:
        if pending_id and (_pending is None or _pending.id != pending_id):
            return False
        p, _pending = _pending, None

    _hide()

    if p is None:
        return False

    if p.expired():
        _log(f"SYS: Confirmation expired — {p.title}")
        return False

    if not accepted:
        _log(f"SYS: Cancelled — {p.title}")
        _record(p, "Cancelado", "ok")
        return True

    def _worker():
        try:
            result = p.run() or "Done."
            _log(f"SYS: Confirmed — {p.title}. {result}")
            _record(p, "Confirmado", None, result)
        except Exception as e:
            _log(f"ERR: {p.title} failed — {e}")
            _record(p, "Confirmado", "fail", str(e))

    threading.Thread(target=_worker, daemon=True,
                     name=f"confirm-{p.key}").start()
    return True


def pending_title() -> str:
    """'' when nothing is waiting. Lets an action avoid stacking two banners."""
    with _lock:
        if _pending is None:
            return ""
        if _pending.expired():
            return ""
        return _pending.title
