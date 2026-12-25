"""
dashboard/server.py — JARVIS Local HTTP Dashboard

The one channel between JARVIS and a phone: chat, voice, files, media keys,
battery and notifications. Two ways in, both to this same server:

  * https://<pc>.<rede>.ts.net   through Tailscale (dashboard/tailscale.py).
    A certificate phones accept, so the microphone, notifications and
    installing as an app all work, at home or away.
  * http://<ip>:8000             on the local network, with nothing installed.
    No microphone and no notifications: browsers refuse both without HTTPS.

Install deps:  pip install fastapi "uvicorn[standard]" cryptography
"""

import asyncio
import base64
import hashlib
import re
import secrets
import shutil
import socket
import string
import threading
import time
from pathlib import Path

from core import confirm
from dashboard import passkey, tailscale
from dashboard.phones import PhoneBook, device_name

_DEPS_OK = False
try:
    from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Request
    from fastapi.responses import HTMLResponse, JSONResponse, FileResponse
    import uvicorn
    _DEPS_OK = True
except ImportError:
    pass

# python-multipart is required for file uploads — optional dependency
_UPLOAD_OK = False
try:
    from fastapi import UploadFile, File as FastAPIFile
    _UPLOAD_OK = True
except Exception:
    pass

BASE_DIR    = Path(__file__).resolve().parent.parent
STATIC_DIR  = Path(__file__).parent / "static"
# The port people TYPE, and the port the app actually runs on.
#
# They are not the same, and that is the fix for the most confusing failure
# this dashboard had. A bare `192.168.1.108:8000` typed into a phone browser is
# tried over HTTP; against a TLS listener that means the connection is accepted,
# found to carry no handshake, and closed — which Chrome reports as "refused to
# connect". The server is running perfectly and the user is told it is off.
#
# So the port people reach for answers in the protocol they reach for it with,
# and sends them one hop to the secure one. The QR code carries the secure URL
# directly, so it never takes the hop.
PORT        = 8000      # HTTP, redirects to SECURE_PORT
SECURE_PORT = 8001      # HTTPS, the dashboard itself
MAX_UPLOAD_MB = 500

# The media keys a phone may press. A closed list: the phone names one of these,
# never a key.
_MEDIA_KEYS = {
    "play":     "playpause",
    "next":     "nexttrack",
    "prev":     "prevtrack",
    "vol_up":   "volumeup",
    "vol_down": "volumedown",
    "mute":     "volumemute",
}

_active: "DashboardServer | None" = None


def active() -> "DashboardServer | None":
    """The running dashboard, for plugins that talk to the phone."""
    return _active


def _make_uploads_dir() -> Path:
    """Return (and create) the cross-platform uploads folder."""
    for candidate in [
        Path.home() / "Downloads" / "JARVIS Uploads",
        Path.home() / "Documents" / "JARVIS Uploads",
        BASE_DIR / "uploads",
    ]:
        try:
            candidate.mkdir(parents=True, exist_ok=True)
            return candidate
        except Exception:
            pass
    return BASE_DIR / "uploads"


UPLOADS_DIR = _make_uploads_dir()

def _get_gemini_key() -> str | None:
    try:
        import json as _json
        with open(BASE_DIR / "config" / "api_keys.json", "r", encoding="utf-8") as f:
            return _json.load(f).get("gemini_api_key")
    except Exception:
        return None

_KEY_CHARS = [c for c in (string.ascii_uppercase + string.digits)
              if c not in ('O', 'I', 'L', '0', '1')]

# ── AES-256-CBC ───────────────────────────────────────────────────────────────
_AES_SALT = b'JARVIS-DASHBOARD-v1'


# Rounds for the pairing key -> AES key derivation.
#
# WHY THIS IS NOT ONE ROUND OF SHA-256, WHICH IS WHAT IT WAS
#     The pairing key is short because a person has to read it off a screen and
#     type it into a phone. Eight characters from a 31-letter alphabet is about
#     forty bits — fine against someone guessing at the login endpoint, which
#     is rate limited below, and NOT fine against someone who captured one
#     encrypted command and can guess offline as fast as their GPU allows.
#
#     At one round of SHA-256 that offline search is seconds. PBKDF2 at 200k
#     rounds makes each guess about five orders of magnitude more expensive
#     while costing this server ~80 ms once per session, at pairing time, where
#     nobody is waiting on a millisecond.
_KDF_ROUNDS = 200_000


def _derive_key(session_key: str) -> bytes:
    """Pairing key → 32-byte AES-256 key, deliberately slowly. See _KDF_ROUNDS."""
    return hashlib.pbkdf2_hmac(
        "sha256", session_key.encode("utf-8"), _AES_SALT, _KDF_ROUNDS, dklen=32
    )


def _decrypt(aes_key: bytes, enc_b64: str) -> str:
    """Decrypt base64(nonce[12] ‖ ciphertext‖tag) with AES-256-GCM.

    GCM RATHER THAN THE CBC THIS REPLACES
        CBC has no authentication. It hides a message and does nothing to stop
        one being CHANGED: an attacker on the same network can flip bits in the
        ciphertext and the server decrypts whatever falls out, with no way to
        tell. For a channel whose whole purpose is carrying commands to an
        assistant that opens applications and sends messages, "the text was
        secret" is the smaller half of what matters — "the text is the one that
        was sent" is the other half, and CBC never provided it.

        GCM authenticates as it decrypts. A single altered byte raises
        InvalidTag and the request is refused rather than obeyed.

    The old CBC path is not kept as a fallback on purpose. An attacker who can
    choose which format the server accepts can simply choose the weak one, and
    a downgrade left available is a downgrade that will be used.
    """
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    raw = base64.b64decode(enc_b64)
    if len(raw) < 13:
        raise ValueError("ciphertext too short to contain a nonce")
    nonce, payload = raw[:12], raw[12:]
    return AESGCM(aes_key).decrypt(nonce, payload, None).decode("utf-8")


_BLOCK_CACHE = None


def blocking_firewall_rules() -> list:
    """Inbound Windows BLOCK rules aimed at the interpreter running this app.

    Public, read-only and never elevated, so the interface can warn about the
    one failure that is invisible from inside the app: a block rule overrides
    every allow rule, so the server listens correctly and the phone still
    cannot reach it. Empty on every other platform and whenever nothing is
    blocked.

    -> [(rule name, program path), ...]
    """
    import sys
    if sys.platform != "win32":
        return []

    # Cached for the process. Reading every inbound rule costs about a second,
    # and this is called from the Qt thread when the Remote Control panel
    # opens — a second of frozen interface every time, for an answer that only
    # changes when somebody edits their firewall.
    global _BLOCK_CACHE
    if _BLOCK_CACHE is not None:
        return _BLOCK_CACHE
    import os
    import subprocess

    py_exe = sys.executable
    sibling = os.path.join(
        os.path.dirname(py_exe),
        "pythonw.exe" if py_exe.lower().endswith("python.exe") else "python.exe")
    wanted = {py_exe.lower()}
    if os.path.exists(sibling):
        wanted.add(sibling.lower())

    found: list = []
    try:
        r = subprocess.run(
            ["netsh", "advfirewall", "firewall", "show", "rule",
             "name=all", "dir=in", "verbose"],
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=20,
        )
        name = program = None
        for line in r.stdout.splitlines():
            if line.startswith("Rule Name:"):
                name = line.split(":", 1)[1].strip()
                program = None
            elif line.startswith("Program:"):
                program = line.split(":", 1)[1].strip().lower()
            elif line.startswith("Action:"):
                if (name and program and program in wanted
                        and line.split(":", 1)[1].strip().lower() == "block"
                        and (name, program) not in found):
                    found.append((name, program))
    except Exception as exc:
        print(f"[Dashboard] could not read the firewall rules: {exc}")
    _BLOCK_CACHE = found
    return found


def _ensure_network_access(*ports: int) -> None:
    """Cross-platform, best-effort: open port in the OS firewall for LAN access.

    Runs in a background thread — never blocks uvicorn startup.

    Windows : writes a .bat file, runs it elevated via Windows ShellExecuteW
              (native UAC dialog, guaranteed to appear). One-time setup.
    macOS   : osascript admin dialog if the Application Firewall is on.
    Linux   : pkexec GUI → sudo -n → prints manual command as fallback.
    """
    import sys, subprocess, os, tempfile, threading

    # ── Windows ──────────────────────────────────────────────────────────────
    if sys.platform == "win32":
        import ctypes, time

        # Every port in one pass. Called once per port, this asked for
        # elevation once per port — two UAC dialogs for one dashboard, and two
        # racing .bat files whose output interleaved into contradictory
        # messages on the console.
        port_rules = {pt: f"JARVIS Dashboard Port {pt}" for pt in ports}
        prog_rule  = "JARVIS Dashboard Python"

        # BOTH interpreters, because the app runs under either one.
        #
        # THIS IS THE BUG THAT MADE THE PHONE UNREACHABLE FROM THE SHORTCUT.
        #     Started from an editor the app runs under `python.exe`. The
        #     desktop shortcut targets `pythonw.exe`, so that there is no
        #     console window — a different executable, and Windows Firewall
        #     rules are per-executable. Allowing one said nothing about the
        #     other, and the symptom was a dashboard that worked when launched
        #     one way and "refused to connect" when launched the other, on the
        #     same machine and the same network.
        py_exe = sys.executable
        _sibling = os.path.join(os.path.dirname(py_exe),
                                "pythonw.exe" if py_exe.lower().endswith("python.exe")
                                else "python.exe")
        py_exes = [py_exe] + ([_sibling] if os.path.exists(_sibling) else [])

        def _netsh_rule_exists(name: str) -> bool:
            try:
                r = subprocess.run(
                    ["netsh", "advfirewall", "firewall", "show", "rule", f"name={name}"],
                    capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5,
                )
                return r.returncode == 0 and "No rules match" not in r.stdout
            except Exception:
                return False

        def _network_is_public() -> bool:
            try:
                r = subprocess.run(
                    ["powershell", "-NoProfile", "-NonInteractive", "-Command",
                     "(Get-NetConnectionProfile | "
                     "Where-Object {$_.NetworkCategory -eq 'Public'} | "
                     "Measure-Object).Count"],
                    capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=6,
                )
                return r.stdout.strip() not in ("", "0")
            except Exception:
                return False

        # One implementation, at module scope — see blocking_firewall_rules().
        # There were briefly two, and they disagreed about their return type,
        # which surfaced as 'too many values to unpack' in the error path.
        blocked      = blocking_firewall_rules()
        missing_ports = [pt for pt, nm in port_rules.items()
                         if not _netsh_rule_exists(nm)]
        need_prog    = not _netsh_rule_exists(prog_rule)
        need_private = _network_is_public()

        if blocked:
            print(f"[Dashboard] Windows is BLOCKING inbound connections to "
                  f"{', '.join(sorted(set(os.path.basename(e) for e in py_exes)))} "
                  f"({len(blocked)} block rule(s)). Your phone cannot reach the "
                  f"dashboard until those are removed — asking for permission "
                  f"to do that now.")

        if not missing_ports and not need_prog and not need_private and not blocked:
            return  # already fully configured

        # Build a .bat file — netsh + powershell, runs fast when elevated
        bat_lines = ["@echo off"]
        if need_private:
            bat_lines.append(
                'powershell -NoProfile -NonInteractive -Command "'
                'Get-NetConnectionProfile | '
                "Where-Object {$_.NetworkCategory -eq 'Public'} | "
                'Set-NetConnectionProfile -NetworkCategory Private"'
            )
        for pt in missing_ports:
            bat_lines.append(
                f'netsh advfirewall firewall add rule '
                f'name="{port_rules[pt]}" protocol=TCP dir=in '
                f'localport={pt} action=allow'
            )
        # Remove the blocks FIRST. Adding an allow rule beside a block rule
        # changes nothing at all — Windows resolves the conflict in the block's
        # favour — so this is the line that actually fixes the connection.
        for rule_name in sorted({name for name, _program in blocked}):
            bat_lines.append(
                f'netsh advfirewall firewall delete rule '
                f'name="{rule_name}" dir=in'
            )

        if need_prog or blocked:
            # One allow rule per interpreter. `add rule` with an existing name
            # appends rather than replacing, so deleting first keeps this from
            # accumulating a new copy on every launch.
            bat_lines.append(
                f'netsh advfirewall firewall delete rule name="{prog_rule}" dir=in'
            )
            for exe in py_exes:
                bat_lines.append(
                    f'netsh advfirewall firewall add rule '
                    f'name="{prog_rule}" dir=in action=allow '
                    f'program="{exe}" enable=yes'
                )

        # Say what will be attempted, so a UAC prompt nobody expected has a
        # reason attached to it in the terminal.
        if blocked:
            print("[Dashboard] The Windows prompt about to appear is JARVIS "
                  "removing those block rules. Declining it leaves the phone "
                  "dashboard unreachable, and nothing else is affected.")

        bat_body = "\r\n".join(bat_lines) + "\r\n"
        fd, bat_path = tempfile.mkstemp(suffix=".bat", prefix="jarvis_fw_")
        try:
            os.write(fd, bat_body.encode("mbcs"))   # Windows cmd.exe expects ANSI
            os.close(fd)
        except Exception:
            try:
                os.close(fd)
            except Exception:
                pass
            return

        # ── Try running directly (succeeds when already admin) ────────────────
        try:
            r = subprocess.run(
                [bat_path], capture_output=True, timeout=8, shell=True
            )
            if r.returncode == 0:
                print(f"[Dashboard] Firewall configured for {', '.join(str(pt) for pt in ports)}.")
                try:
                    os.unlink(bat_path)
                except Exception:
                    pass
                return
        except Exception:
            pass

        # ── ShellExecuteW: native UAC elevation (most reliable on Windows) ────
        # ShellExecuteW with verb "runas" always shows the UAC dialog regardless
        # of UAC level settings. Non-blocking — uvicorn is already running.
        print("[Dashboard] One-time network setup required.")
        print("[Dashboard] >>> A Windows security dialog will appear — click 'Yes' <<<")
        try:
            ret = ctypes.windll.shell32.ShellExecuteW(
                None,       # hwnd  (no parent window)
                "runas",    # verb  (request elevation)
                bat_path,   # file  (our .bat)
                None,       # params
                None,       # working dir
                0,          # SW_HIDE (run without a visible cmd window)
            )
            if int(ret) > 32:
                # ShellExecuteW returns immediately; bat finishes in ~1 second.
                # Sleep briefly so the rules are in place before the first retry.
                time.sleep(2)
                # CHECK, DO NOT ASSUME. ShellExecuteW succeeding means the
                # dialog was accepted, not that netsh did what was asked — and
                # the whole point of this release is not to report an outcome
                # nobody looked at.
                still = blocking_firewall_rules()
                if still:
                    print("[Dashboard] ⚠️  Windows is STILL blocking inbound "
                          "connections to this interpreter.")
                    print("[Dashboard] ⚠️  Remove these by hand in Windows "
                          "Defender Firewall > Inbound Rules: "
                          + ", ".join(sorted({n for n, _ in still})))
                else:
                    print(f"[Dashboard] Network setup complete — "
                          f"{', '.join(str(pt) for pt in ports)} open.")
                    print("[Dashboard] Refresh your phone browser to connect.")
            else:
                print("[Dashboard] Setup was not allowed.")
                if blocked:
                    print("[Dashboard] Your phone CANNOT reach the dashboard "
                          "until this is done: Windows has block rules for "
                          + ", ".join(sorted({n for n, _ in blocked}))
                          + " which override every allow rule.")
                    print("[Dashboard] Either restart JARVIS and accept the "
                          "prompt, or delete those rules in Windows Defender "
                          "Firewall > Inbound Rules.")
                else:
                    print("[Dashboard] Phone connections may fail until JARVIS "
                          "is run as Administrator.")
        except Exception as e:
            print(f"[Dashboard] Firewall setup error: {e}")
        finally:
            # Cleanup after the bat has had time to run
            def _cleanup(path: str) -> None:
                time.sleep(5)
                try:
                    os.unlink(path)
                except Exception:
                    pass
            threading.Thread(target=_cleanup, args=(bat_path,), daemon=True).start()
        return

    # ── macOS ─────────────────────────────────────────────────────────────────
    if sys.platform == "darwin":
        fw_ctl = "/usr/libexec/ApplicationFirewall/socketfilterfw"
        try:
            r = subprocess.run(
                [fw_ctl, "--getglobalstate"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5,
            )
            if "disabled" in r.stdout.lower():
                return  # firewall off — nothing to do

            py = sys.executable
            listed = subprocess.run(
                [fw_ctl, "--listapps"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5,
            )
            if py in listed.stdout:
                return  # already allowed

            print("[Dashboard] One-time network setup — enter your password in the macOS dialog.")
            subprocess.run(
                ["osascript", "-e",
                 f'do shell script "{fw_ctl} --add {py} && {fw_ctl} --unblockapp {py}"'
                 f' with administrator privileges'],
                timeout=60,
            )
        except Exception:
            pass  # macOS firewall is off by default — silent failure is fine
        return

    # ── Linux ─────────────────────────────────────────────────────────────────
    port = ports[0]      # the one the dashboard answers on by default

    def _privileged(cmd: list[str]) -> bool:
        for prefix in (["pkexec"], ["sudo", "-n"]):
            try:
                r = subprocess.run(prefix + cmd, capture_output=True, timeout=30)
                if r.returncode == 0:
                    return True
            except Exception:
                pass
        return False

    try:  # ufw
        r = subprocess.run(["ufw", "status"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5)
        if "active" in r.stdout.lower():
            if _privileged(["ufw", "allow", f"{port}/tcp"]):
                print(f"[Dashboard] ufw: port {port} allowed.")
            else:
                print(f"[Dashboard] Run manually:  sudo ufw allow {port}/tcp")
            return
    except FileNotFoundError:
        pass

    try:  # firewalld
        r = subprocess.run(
            ["firewall-cmd", "--state"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5,
        )
        if "running" in r.stdout.lower():
            ok = (_privileged(["firewall-cmd", "--add-port", f"{port}/tcp", "--permanent"])
                  and _privileged(["firewall-cmd", "--reload"]))
            if ok:
                print(f"[Dashboard] firewalld: port {port} allowed.")
            else:
                print(f"[Dashboard] Run manually:  sudo firewall-cmd --add-port={port}/tcp --permanent && sudo firewall-cmd --reload")
            return
    except FileNotFoundError:
        pass

    try:  # iptables (not persistent but works until reboot)
        r = subprocess.run(["iptables", "-L", "INPUT", "-n"], capture_output=True, timeout=5)
        if r.returncode == 0:
            if _privileged(["iptables", "-A", "INPUT", "-p", "tcp", "--dport", str(port), "-j", "ACCEPT"]):
                print(f"[Dashboard] iptables: port {port} opened.")
            else:
                print(f"[Dashboard] Run manually:  sudo iptables -A INPUT -p tcp --dport {port} -j ACCEPT")
    except FileNotFoundError:
        pass  # no iptables means firewall is probably off — nothing to do




# ── helpers ───────────────────────────────────────────────────────────────────

def _local_ip() -> str:
    """Return the best LAN-facing IPv4 address, no internet required."""
    # Method 1: route trick (fast, works when internet is available)
    for probe in ("8.8.8.8", "1.1.1.1", "192.168.1.1"):
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.settimeout(0.5)
            s.connect((probe, 80))
            ip = s.getsockname()[0]
            s.close()
            if not ip.startswith("127."):
                return ip
        except Exception:
            pass

    # Method 2: hostname resolution (works offline on most systems)
    try:
        ip = socket.gethostbyname(socket.gethostname())
        if not ip.startswith("127."):
            return ip
    except Exception:
        pass

    # Method 3: enumerate all interfaces (fully offline, no external deps)
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if not ip.startswith("127.") and not ip.startswith("169.254."):
                return ip
    except Exception:
        pass

    return "127.0.0.1"


def _ensure_certs() -> bool:
    """
    Make sure config/certs holds a TLS key pair, generating a self-signed one the
    first time the dashboard runs.

    The pair is deliberately NOT shipped in the repository. A private key that
    every user downloads is the same as having no private key at all: anyone can
    present a certificate that matches it. Generating locally gives each install
    its own key, costs about a second, and happens exactly once.

    Returns True when a usable pair exists afterwards; False leaves the caller on
    plain HTTP, which still works — the QR code simply encodes http:// instead.
    """
    certs = BASE_DIR / "config" / "certs"
    key_p = certs / "jarvis.key"
    crt_p = certs / "jarvis.crt"
    if key_p.exists() and crt_p.exists():
        return True

    try:
        import datetime
        import ipaddress
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.x509.oid import NameOID
    except ImportError:
        print("[Dashboard] cryptography not installed — serving over plain HTTP.")
        print("[Dashboard] For HTTPS run:  pip install cryptography")
        return False

    try:
        certs.mkdir(parents=True, exist_ok=True)
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

        who = x509.Name([
            x509.NameAttribute(NameOID.COMMON_NAME, "JARVIS Dashboard"),
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, "JARVIS"),
        ])

        # The SAN has to cover every address the phone might use: the LAN IP the
        # QR code encodes, plus localhost when testing on the machine itself.
        alt = [x509.DNSName("localhost"),
               x509.IPAddress(ipaddress.IPv4Address("127.0.0.1"))]
        try:
            lan = _local_ip()
            if not lan.startswith("127."):
                alt.append(x509.IPAddress(ipaddress.IPv4Address(lan)))
        except Exception:
            pass          # no LAN address resolvable — localhost entries still work

        # Timezone-aware UTC: datetime.utcnow() is deprecated from Python 3.12 on,
        # and the builder normalises aware values to UTC itself.
        now = datetime.datetime.now(datetime.timezone.utc)
        cert = (
            x509.CertificateBuilder()
            .subject_name(who)
            .issuer_name(who)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=3650))
            .add_extension(x509.SubjectAlternativeName(alt), critical=False)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .sign(key, hashes.SHA256())
        )

        key_p.write_bytes(key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.TraditionalOpenSSL,
            encryption_algorithm=serialization.NoEncryption(),
        ))
        crt_p.write_bytes(cert.public_bytes(serialization.Encoding.PEM))

        try:
            import os as _os
            _os.chmod(key_p, 0o600)   # best effort — largely a no-op on Windows
        except Exception:
            pass

        print(f"[Dashboard] Generated a self-signed certificate for this machine: {certs}")
        return True
    except Exception as e:
        print(f"[Dashboard] Certificate generation failed ({e}) — serving over plain HTTP.")
        return False


def _read(name: str) -> str:
    return (STATIC_DIR / name).read_text(encoding="utf-8")


def _clean_battery(data: dict) -> dict:
    """Only what is expected, as the type expected: the model reads this."""
    level = data.get("battery")
    ok = isinstance(level, (int, float)) and not isinstance(level, bool) and 0 <= level <= 100
    return {"battery": int(level) if ok else None,
            "charging": data.get("charging") is True if ok else None}


# ── DashboardServer ───────────────────────────────────────────────────────────

# How long an auth token stays valid, and how many failed logins an address
# gets before it has to wait.
#
# The old code had neither. A token, once issued, worked until the process
# ended — no expiry, no logout — and /login accepted unlimited guesses at the
# pairing key as fast as a script could send them. Eight characters is a large
# space, but "large" is not the same as "let them try forever": the point of a
# limit is that an attacker's cost grows while a person who mistypes their key
# twice never notices it exists.
_TOKEN_TTL_SECONDS = 12 * 3600
_LOGIN_MAX_TRIES   = 6
_LOGIN_WINDOW      = 300.0      # seconds the counter looks back over
_LOGIN_LOCKOUT     = 300.0      # seconds an address waits after using them up


class _Throttle:
    """Failed-attempt counter, per client address.

    Deliberately tiny and in memory: it protects a pairing key that is itself
    only alive for ten minutes, so nothing here needs to survive a restart.
    Successful logins clear the count, which keeps a household on one address
    from locking itself out because somebody fumbled the code once.
    """

    def __init__(self):
        self._fails: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def blocked_for(self, who: str) -> float:
        """Seconds this address must wait, or 0."""
        now = time.time()
        with self._lock:
            tries = [t for t in self._fails.get(who, []) if now - t < _LOGIN_WINDOW]
            self._fails[who] = tries
            if len(tries) < _LOGIN_MAX_TRIES:
                return 0.0
            return max(0.0, _LOGIN_LOCKOUT - (now - tries[-1]))

    def record_failure(self, who: str) -> None:
        with self._lock:
            self._fails.setdefault(who, []).append(time.time())

    def clear(self, who: str) -> None:
        with self._lock:
            self._fails.pop(who, None)


class DashboardServer:

    def __init__(self):
        global _active
        _active = self
        self._ip                          = _local_ip()
        self._loop: asyncio.AbstractEventLoop | None = None
        # Changes on every launch, so a page can tell "I missed a few messages"
        # from "this is a different run and my numbering means nothing".
        self._boot                        = secrets.token_hex(4)
        self._seq                         = 0
        self._state                       = ""   # last "active" / "sleeping"
        self._phones = PhoneBook(BASE_DIR / "config" / "phone_devices.json")
        self._token_device: dict[str, str] = {}   # auth_token → phone id
        self._phone_status: dict[str, dict] = {}  # phone id → battery
        # https address on the private network, or why there is none yet
        self._secure_url                  = ""
        self._secure_hint                 = ""
        self._tunnel: threading.Thread | None = None
        # Phones playing JARVIS's voice: socket → its outgoing queue and whether
        # it asked for the computer's own speakers to stay quiet meanwhile.
        self._speakers: dict[WebSocket, dict] = {}
        self._challenges                  = passkey.Challenges()
        confirm.subscribe(self._on_confirm)
        # token -> issued-at. A set had no way to expire anything; this does,
        # and `_auth` sweeps as it reads so nothing has to run a timer.
        self._tokens: dict[str, float]    = {}
        self._token_keys: dict[str, str]  = {}   # auth_token → session_key
        self._aes_cache:  dict[str, bytes]= {}   # session_key → AES bytes
        self._clients: dict[WebSocket, str] = {}  # socket → its auth token
        self._history: list[dict]         = []
        self._command_queue               = asyncio.Queue()
        self._wake_callback               = None
        self._connect_callback            = None
        self._pending_keys: dict[str, float] = {}
        self._throttle                    = _Throttle()
        self._phone_audio_queue: asyncio.Queue    = asyncio.Queue(maxsize=200)
        self._uploads_dir                 = UPLOADS_DIR
        # Set by serve() when the port could not be taken, so the UI can say
        # why the QR code leads nowhere instead of showing it regardless.
        self._bind_error: str = ""
        self._login_html                  = _read("login.html")
        self._app_html                    = _read("app.html")
        self.app                          = self._build_app()

    # ── one-time key management ───────────────────────────────────────────

    def new_key(self, expiry_secs: int = 600) -> str:
        now = time.time()
        self._pending_keys = {k: v for k, v in self._pending_keys.items() if v > now}
        key = ''.join(secrets.choice(_KEY_CHARS) for _ in range(8))
        self._pending_keys[key] = now + expiry_secs
        return key

    @staticmethod
    def _ssl_enabled() -> bool:
        """Is HTTPS switched on? Off unless the user asked for it.

        WHY THE DEFAULT IS PLAIN HTTP, AFTER A RELEASE THAT MADE TLS MANDATORY
            The certificate has to be self-signed — there is no certificate
            authority on earth that will vouch for 192.168.1.108 — and a phone
            treats a self-signed certificate as an attack. Chrome shows a
            full-page interstitial; a QR scanner that opens links in its own
            in-app browser often shows nothing at all and offers no way to
            proceed, because those views deliberately have no "Advanced" button.

            So the practical result of requiring TLS was a dashboard nobody
            could reach, which is not a more secure product than one they can.
            The pairing key, the rate limit, the token expiry and the
            revoke-all-devices fix are all unaffected and all still apply.

            What IS lost over plain HTTP is the AES-GCM layer, because
            `crypto.subtle` does not exist outside a secure context. The page
            says so on its own badge rather than pretending, and commands then
            travel the local network in clear — which is what this dashboard
            did for every release before this one.

            Turn it on with "dashboard_https": true in config/api_keys.json if
            the network is one where that matters; the certificate is generated
            automatically and you will have to accept it once per device.
        """
        try:
            import json as _json
            with open(BASE_DIR / "config" / "api_keys.json", "r",
                      encoding="utf-8") as f:
                if not _json.load(f).get("dashboard_https"):
                    return False
        except Exception:
            return False
        certs = BASE_DIR / "config" / "certs"
        return (certs / "jarvis.key").exists() and (certs / "jarvis.crt").exists()

    def get_url(self) -> str:
        """The full URL the QR code carries — always with its scheme, so a
        scanner never has to guess."""
        if self._secure_url:
            return self._secure_url
        if self._ssl_enabled():
            return f"https://{self._ip}:{SECURE_PORT}"
        return f"http://{self._ip}:{PORT}"

    def get_manual_url(self) -> str:
        """What to type into a phone browser by hand.

        Points at the redirect port when TLS is on, because a bare `ip:port`
        typed into a browser is tried over HTTP — and HTTP against the TLS port
        looks exactly like the server being switched off. The redirector speaks
        HTTP, so it answers, and sends the browser on to the secure page.
        """
        local = f"{self._ip}:{PORT}"
        if self._secure_url:
            return f"{self._secure_url}\nsem Tailscale, no mesmo Wi-Fi: {local}"
        return local

    def get_hint(self) -> str:
        """What is missing for the secure address, for the pairing panel."""
        return "" if self._secure_url else self._secure_hint

    def refresh_tunnel(self, wait: float = 0) -> None:
        """Ask Tailscale for the address again, off-thread.

        Runs at startup and whenever the pairing panel opens, so installing it
        while JARVIS is up needs no restart. The panel waits a moment for the
        answer, because the QR code it draws depends on it — but only a moment:
        that is the Qt thread."""
        if self._tunnel is None or not self._tunnel.is_alive():
            def _look():
                tls = self._ssl_enabled()
                try:
                    url, hint = tailscale.ensure(SECURE_PORT if tls else PORT, tls)
                except Exception as e:
                    url, hint = "", f"O Tailscale não respondeu ({type(e).__name__})."
                self._secure_url, self._secure_hint = url, hint
                print(f"[Dashboard] {url or hint}")

            self._tunnel = threading.Thread(target=_look, daemon=True, name="tailscale")
            self._tunnel.start()
        if wait:
            self._tunnel.join(wait)

    def _aes_key(self, session_key: str) -> bytes:
        if session_key not in self._aes_cache:
            self._aes_cache[session_key] = _derive_key(session_key)
        return self._aes_cache[session_key]

    def _decrypt(self, token: str, enc_b64: str) -> str | None:
        sk = self._token_keys.get(token)
        if not sk:
            return None
        try:
            return _decrypt(self._aes_key(sk), enc_b64)
        except Exception:
            return None

    # ── callbacks ────────────────────────────────────────────────────────

    def set_wake_callback(self, fn) -> None:
        self._wake_callback = fn

    def set_connect_callback(self, fn) -> None:
        self._connect_callback = fn

    # ── broadcast ────────────────────────────────────────────────────────

    async def broadcast(self, msg: dict) -> None:
        self._seq += 1
        msg = {**msg, "n": self._seq}
        if msg.get("type") == "status":
            self._state = msg.get("state", "")
        self._history.append(msg)
        if len(self._history) > 300:
            self._history = self._history[-300:]
        for ws in list(self._clients):
            try:
                await ws.send_json(msg)
            except Exception:
                self._clients.pop(ws, None)

    # ── for plugins (called from worker threads) ─────────────────────────

    def phones(self) -> list[dict]:
        """Every paired phone: name, whether its page is open, battery."""
        online = {self._token_device.get(t) for t in list(self._clients.values())}
        return [
            {"name": name, "online": device in online,
             **self._phone_status.get(device, {"battery": None, "charging": None})}
            for device, name in self._phones.names().items()
        ]

    def notify(self, body: str, title: str = "JARVIS") -> dict:
        """Send a notification. -> {"pushed", "open_pages", "errors"}"""
        pages = len(self._clients)
        if self._loop:
            asyncio.run_coroutine_threadsafe(
                self.broadcast({"type": "notice", "text": body}), self._loop)
        pushed, errors = self._phones.push(title, body, self._contact())
        return {"pushed": pushed, "open_pages": pages, "errors": errors}

    def share_file(self, path: Path) -> dict:
        """Put a file from this computer in front of the phones, the same way an
        upload shows up. -> what notify() returns."""
        size = path.stat().st_size
        if size > MAX_UPLOAD_MB * 1024 * 1024:
            raise ValueError(f"passa de {MAX_UPLOAD_MB} MB")
        if path.resolve().parent == self._uploads_dir.resolve():
            dest = path
        else:
            dest, n = self._uploads_dir / path.name, 1
            while dest.exists():
                dest = self._uploads_dir / f"{path.stem}_{n}{path.suffix}"
                n += 1
            shutil.copyfile(path, dest)
        pages = len(self._clients)
        if self._loop:
            asyncio.run_coroutine_threadsafe(self.broadcast(
                {"type": "file_received", "name": dest.name, "size": size}), self._loop)
        pushed, errors = self._phones.push(
            "Arquivo do PC", dest.name, self._contact())
        return {"pushed": pushed, "open_pages": pages, "errors": errors}

    def disconnect_phones(self) -> int:
        """Forget every phone and close whatever they have open."""
        if self._loop is None:
            return self._phones.remove_all()
        return asyncio.run_coroutine_threadsafe(
            self._revoke(None), self._loop).result(10)

    # ── the voice, on the phone ──────────────────────────────────────────

    @property
    def speaker_count(self) -> int:
        return len(self._speakers)

    @property
    def speaker_solo(self) -> bool:
        """Should the computer stay quiet because a phone is doing the talking?"""
        return any(s["solo"] for s in self._speakers.values())

    def feed_speaker(self, pcm: bytes) -> None:
        """24 kHz mono 16-bit, at the moment it goes to the speakers. Event-loop
        thread only. Never waits: a phone with a bad signal loses sound, the
        computer does not lose its place."""
        for s in self._speakers.values():
            q = s["queue"]
            if q.full():
                q.get_nowait()
            q.put_nowait(pcm)

    def flush_speaker(self) -> None:
        """Interrupted: drop what the phones have not played yet. Any thread."""
        def _flush():
            for s in self._speakers.values():
                while not s["queue"].empty():
                    s["queue"].get_nowait()
                s["queue"].put_nowait(None)
        if self._loop and self._speakers:
            self._loop.call_soon_threadsafe(_flush)

    # ── confirmations, on the phone ──────────────────────────────────────

    def _on_confirm(self, request: dict | None) -> None:
        """core/confirm.py has a new request, or the last one is over."""
        if self._loop is None:
            return
        asyncio.run_coroutine_threadsafe(self._send_all(
            {"type": "confirm", "request": request}), self._loop)
        able = self._phones.confirmers() if request else []
        if able:
            def _push():
                for device in able:
                    self._phones.push("JARVIS pede confirmação", request["title"],
                                      self._contact(), device)
            threading.Thread(target=_push, daemon=True, name="confirm-push").start()

    async def _send_all(self, msg: dict, device: str | None = None) -> None:
        """To open pages, without keeping it: a button that is gone must not
        come back when a phone reconnects."""
        for ws, tok in list(self._clients.items()):
            if device in (None, self._token_device.get(tok)):
                try:
                    await ws.send_json(msg)
                except Exception:
                    self._clients.pop(ws, None)

    def _contact(self) -> str:
        # Push services want an address for whoever is sending. Apple refuses a
        # made-up local one, so it is the page's own https address.
        return self._secure_url or "mailto:jarvis@example.com"

    async def _revoke(self, mine: str | None) -> int:
        """Drop every phone but the one holding token `mine`."""
        count = self._phones.remove_all(but=self._token_device.get(mine or ""))
        for tok in [t for t in self._tokens if t != mine]:
            self._drop_token(tok)
        sockets = [*self._clients.items(),
                   *((ws, s["token"]) for ws, s in self._speakers.items())]
        for ws, tok in sockets:
            if tok != mine:
                self._clients.pop(ws, None)
                try:
                    await ws.close(code=4001)
                except Exception:
                    pass
        return count

    def _drop_token(self, tok: str) -> None:
        self._tokens.pop(tok, None)
        self._token_device.pop(tok, None)
        key = self._token_keys.pop(tok, None)
        if key not in self._token_keys.values():
            self._aes_cache.pop(key, None)

    def _open_session(self, session_key: str, device: str) -> str:
        """A fresh auth token for a phone that has just proved who it is."""
        now = time.time()
        for old in [t for t, at in self._tokens.items() if now - at > _TOKEN_TTL_SECONDS]:
            self._drop_token(old)
        tok = secrets.token_urlsafe(32)
        self._tokens[tok] = now
        self._token_keys[tok] = session_key
        self._token_device[tok] = device
        return tok

    def _press_media(self, action: str) -> str:
        """'' on success, or the reason. Blocking — call it in a thread."""
        try:
            import pyautogui
            pyautogui.press(_MEDIA_KEYS[action])
            return ""
        except Exception as e:
            return f"O PC não aceitou o comando de mídia ({type(e).__name__})."

    # ── FastAPI app ───────────────────────────────────────────────────────

    def _build_app(self) -> "FastAPI":
        app = FastAPI(docs_url=None, redoc_url=None)

        @app.middleware("http")
        async def _guard(request: Request, call_next):
            # Funnel is Tailscale's "open this to the whole internet". Nothing
            # here turns it on; if somebody did by hand, this page is not for
            # the people it lets in.
            if request.headers.get("tailscale-funnel-request"):
                return JSONResponse({"error": "Not available"}, status_code=403)
            return await call_next(request)

        def _secure(req: Request) -> bool:
            """Did the phone arrive over HTTPS? uvicorn takes the scheme from
            X-Forwarded-Proto only when the sender is this machine, which is
            where Tailscale forwards from — nobody on the LAN can claim it."""
            return req.url.scheme == "https"

        def _pair(req: Request, session_key: str) -> tuple[str, str]:
            """(auth token, device token) for a phone that used a valid key."""
            dev_tok, device = self._phones.add(
                device_name(req.headers.get("user-agent", "")), keep=_secure(req))
            tok = self._open_session(session_key, device)
            self._aes_key(session_key)               # pre-derive & cache
            if self._connect_callback:
                self._connect_callback()
            asyncio.create_task(self.broadcast(
                {"type": "sys", "text": "Celular conectado."}))
            return tok, dev_tok

        def _valid(tok: str) -> bool:
            """Is this token live? Expired ones are dropped as they are found,
            which keeps the sweep free and needs no background timer."""
            if not tok:
                return False
            issued = self._tokens.get(tok)
            if issued is None:
                return False
            if time.time() - issued > _TOKEN_TTL_SECONDS:
                self._drop_token(tok)
                return False
            return True

        def _auth(req: Request) -> bool:
            return _valid(req.headers.get("authorization", "")
                          .removeprefix("Bearer ").strip())

        def _who(req: Request) -> str:
            """The client address a throttle counts against."""
            return (getattr(getattr(req, "client", None), "host", "") or "unknown")

        @app.get("/login", response_class=HTMLResponse)
        async def login_page():
            return HTMLResponse(self._login_html)

        @app.get("/", response_class=HTMLResponse)
        async def index():
            # Auth is handled client-side via sessionStorage bearer token.
            # Server-side header auth can't work here because browser navigations
            # don't send custom headers (location.href doesn't carry Authorization).
            return HTMLResponse(self._app_html, headers={"Cache-Control": "no-cache"})

        # ── Installable app ──────────────────────────────────────────────────
        # Public on purpose: the browser asks for these before anyone logs in,
        # and there is nothing in them but a name and an icon.

        def _static(name: str, media_type: str):
            async def _serve():
                return FileResponse(STATIC_DIR / name, media_type=media_type,
                                    headers={"Cache-Control": "no-cache"})
            return _serve

        for _name, _type in (
            ("manifest.webmanifest", "application/manifest+json"),
            ("sw.js",                "text/javascript"),
            ("icon-192.png",         "image/png"),
            ("icon-512.png",         "image/png"),
            ("icon-maskable.png",    "image/png"),
            ("apple-touch-icon.png", "image/png"),
        ):
            app.get(f"/{_name}")(_static(_name, _type))

        @app.post("/login")
        async def login(req: Request):
            who  = _who(req)
            wait = self._throttle.blocked_for(who)
            if wait > 0:
                # 429 rather than 401 on purpose: it tells an honest user why
                # their correct key was refused, and it tells a script that
                # guessing is not working.
                return JSONResponse(
                    {"ok": False,
                     "error": f"Muitas tentativas. Espere "
                              f"{int(wait) + 1} segundos."},
                    status_code=429,
                )
            body    = await req.json()
            entered = str(body.get("pin", "")).strip().upper()
            now     = time.time()
            if entered in self._pending_keys and self._pending_keys[entered] > now:
                self._throttle.clear(who)
                del self._pending_keys[entered]          # one-time use
                tok, dev_tok = _pair(req, entered)
                # Bearer token in response body — no cookies needed (works on any browser/HTTP)
                return JSONResponse({"ok": True, "token": tok, "device_token": dev_tok})
            self._throttle.record_failure(who)
            return JSONResponse({"ok": False, "error": "Código errado ou vencido"},
                                status_code=401)

        @app.get("/auto-login")
        async def auto_login(req: Request, key: str = ""):
            """QR code target — validates one-time key, creates session, redirects phone."""
            now  = time.time()
            who  = _who(req)
            good = (self._throttle.blocked_for(who) <= 0
                    and self._pending_keys.get(key, 0) > now)
            if not good:
                # The same count as /login: a guess is a guess whichever door
                # it is tried at.
                self._throttle.record_failure(who)
                return HTMLResponse("""<!DOCTYPE html>
<html lang="pt-BR"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width">
<style>
  body{background:#07090f;color:#dde3ed;font-family:sans-serif;
       display:flex;align-items:center;justify-content:center;height:100vh;margin:0;text-align:center}
  h2{color:#f87171;margin-bottom:12px}p{color:#5e6a7e;font-size:14px}
</style></head>
<body><div><h2>Link vencido</h2>
<p>Abra <strong style="color:#dde3ed">Acesso Remoto</strong> no JARVIS para gerar outro QR code.</p>
</div></body></html>""")

            del self._pending_keys[key]
            tok, dev_tok = _pair(req, key)

            return HTMLResponse(f"""<!DOCTYPE html>
<html><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width">
<style>
  body{{background:#07090f;color:#dde3ed;font-family:sans-serif;
       display:flex;align-items:center;justify-content:center;height:100vh;margin:0;text-align:center}}
  p{{color:#5e6a7e;font-size:14px}}
</style></head>
<body>
<script>
  sessionStorage.setItem('jarvis_token','{tok}');
  sessionStorage.setItem('jarvis_key','{key}');
  localStorage.setItem('jarvis_device_token','{dev_tok}');
  setTimeout(function(){{location.replace('/')}},400);
</script>
<p>Conectando ao JARVIS…</p>
</body></html>""")

        @app.post("/api/device-login")
        async def device_login_ep(req: Request):
            """Return a fresh auth token for a previously paired device token."""
            try:
                body = await req.json()
            except Exception:
                return JSONResponse({"ok": False}, status_code=400)
            dev_tok = (body.get("device_token") or "").strip()
            device = self._phones.check(dev_tok) if dev_tok else None
            if device is None:
                return JSONResponse({"ok": False}, status_code=401)
            # A new key each time, so nothing that decrypts traffic is ever
            # written to disk. No "connected" callback: a phone reopening the
            # app is not a pairing, and it would tick off a QR code that
            # somebody else is about to scan.
            session_key = secrets.token_urlsafe(24)
            tok = self._open_session(session_key, device)
            return JSONResponse({"ok": True, "token": tok, "key": session_key})

        @app.post("/api/revoke-devices")
        async def revoke_devices(req: Request):
            """Invalidate all persistent device tokens (admin action)."""
            if not _auth(req):
                return JSONResponse({"error": "Unauthorized"}, status_code=401)
            # ALSO drop the live tokens, which this did not do.
            #
            # It cleared the remembered devices and left every session those
            # devices had already opened working until the app restarted — so
            # "revoke all devices" revoked nothing anybody was currently using,
            # which is the one case somebody presses it for.
            #
            # The caller's own token is kept, or pressing the button would log
            # out the person who pressed it.
            mine  = req.headers.get("authorization", "").removeprefix("Bearer ").strip()
            live  = len(self._tokens) - 1
            count = await self._revoke(mine)
            return JSONResponse({"ok": True, "revoked": count, "sessions_ended": live})

        @app.post("/api/command")
        async def command(req: Request):
            if not _auth(req):
                return JSONResponse({"error": "Unauthorized"}, status_code=401)
            body  = await req.json()
            token = req.headers.get("authorization", "").removeprefix("Bearer ").strip()
            enc   = body.get("enc", "")
            if enc:
                text = self._decrypt(token, enc)
                if text is None:
                    return JSONResponse({"error": "Decryption failed"}, status_code=400)
            else:
                text = (body.get("text") or "").strip()
            if text:
                await self._command_queue.put(text)
                if self._wake_callback:
                    self._wake_callback()
            return JSONResponse({"ok": True})

        @app.post("/api/push")
        async def push_ep(req: Request):
            """Turn notifications on (`subscription`) or off (null) for this phone."""
            if not _auth(req):
                return JSONResponse({"error": "Unauthorized"}, status_code=401)
            try:
                sub = (await req.json()).get("subscription")
            except Exception:
                return JSONResponse({"error": "Bad request"}, status_code=400)
            tok    = req.headers.get("authorization", "").removeprefix("Bearer ").strip()
            device = self._token_device.get(tok, "")
            if not self._phones.subscribe(device, sub):
                return JSONResponse({"error": "Subscription refused"}, status_code=400)
            if sub is None:
                return JSONResponse({"ok": True})
            sent, errors = await asyncio.to_thread(
                self._phones.push, "JARVIS", "Notificações ativadas neste aparelho.",
                self._contact(), device)
            return JSONResponse({"ok": sent > 0, "error": ", ".join(errors)})

        @app.post("/api/wake")
        async def wake_ep(req: Request):
            if not _auth(req):
                return JSONResponse({"error": "Unauthorized"}, status_code=401)
            if self._wake_callback:
                self._wake_callback()
            return JSONResponse({"ok": True})

        # ── Phone mic real-time audio → Gemini Live ──────────────────────────

        @app.websocket("/ws/phone-audio")
        async def phone_audio_ws(websocket: WebSocket, token: str = ""):
            tok = token.strip()
            await websocket.accept()
            if not _valid(tok):
                await websocket.close(code=4001)
                return
            asyncio.create_task(self.broadcast(
                {"type": "sys", "text": "Microfone do celular ligado."}
            ))
            try:
                while True:
                    data = await websocket.receive_bytes()
                    try:
                        self._phone_audio_queue.put_nowait(
                            {"data": data, "mime_type": "audio/pcm"}
                        )
                    except asyncio.QueueFull:
                        pass  # drop frame rather than block
            except WebSocketDisconnect:
                pass
            finally:
                asyncio.create_task(self.broadcast(
                    {"type": "sys", "text": "Microfone do celular desligado."}
                ))

        @app.websocket("/ws/speaker")
        async def speaker_ws(websocket: WebSocket, token: str = "", solo: int = 0):
            """JARVIS's voice, to a phone that asked to hear it."""
            tok = token.strip()
            await websocket.accept()
            if not _valid(tok):
                await websocket.close(code=4001)
                return
            queue: asyncio.Queue = asyncio.Queue(maxsize=25)   # ~5 s
            mine = {"queue": queue, "solo": bool(solo), "token": tok}

            async def _pump():
                while True:
                    pcm = await queue.get()
                    if pcm is None:
                        await websocket.send_text("flush")
                    else:
                        await websocket.send_bytes(pcm)

            self._speakers[websocket] = mine
            pump = asyncio.create_task(_pump())
            try:
                while True:
                    text = await websocket.receive_text()
                    if text in ("solo", "both"):
                        mine["solo"] = text == "solo"
            except (WebSocketDisconnect, RuntimeError, KeyError):
                pass
            finally:
                self._speakers.pop(websocket, None)
                pump.cancel()

        # ── Confirming an action from the phone ──────────────────────────────
        #
        # Two steps, both ending in a signature only the phone's own fingerprint
        # or PIN can release (dashboard/passkey.py). Enrolling a phone is itself
        # a confirmation, answered at the computer: whoever holds a stolen
        # session cannot make themselves a confirmer.

        def _device(req: Request) -> str:
            return self._token_device.get(
                req.headers.get("authorization", "").removeprefix("Bearer ").strip(), "")

        async def _body(req: Request) -> dict:
            try:
                data = await req.json()
            except Exception:
                return {}
            return data if isinstance(data, dict) else {}

        def _refuse(why: str, status: int = 400):
            return JSONResponse({"ok": False, "error": why}, status_code=status)

        @app.post("/api/passkey/begin")
        async def passkey_begin(req: Request):
            if not _auth(req):
                return _refuse("Unauthorized", 401)
            if not self._secure_url:
                return _refuse("só funciona pelo endereço do Tailscale")
            return JSONResponse({
                "ok": True, "challenge": self._challenges.new(_device(req), "enrol")})

        @app.post("/api/passkey/finish")
        async def passkey_finish(req: Request):
            if not _auth(req):
                return _refuse("Unauthorized", 401)
            device = _device(req)
            key, why = passkey.register(
                await _body(req), self._challenges.take(device, "enrol"), self._secure_url)
            if key is None:
                return _refuse(why)
            if confirm.pending_title():
                return _refuse("há outra confirmação esperando no PC; responda ela primeiro")
            name = self._phones.names().get(device, "Celular")

            def _allow() -> str:
                ok = self._phones.set_passkey(device, key)
                asyncio.run_coroutine_threadsafe(self._send_all(
                    {"type": "passkey", "on": ok}, device), self._loop)
                return "Pronto." if ok else "O celular não está mais pareado."

            confirm.request(
                key="passkey", title=f"Deixar este {name} confirmar ações",
                detail="Ele vai poder autorizar desligar o PC, rodar código e outras "
                       "ações perigosas, sempre com a digital ou o PIN. Só aceite se "
                       "foi você que pediu agora, no celular.",
                run=_allow)
            return JSONResponse({"ok": True})

        @app.post("/api/passkey/remove")
        async def passkey_remove(req: Request):
            if not _auth(req):
                return _refuse("Unauthorized", 401)
            self._phones.set_passkey(_device(req), None)
            return JSONResponse({"ok": True})

        @app.post("/api/confirm/begin")
        async def confirm_begin(req: Request):
            if not _auth(req):
                return _refuse("Unauthorized", 401)
            device  = _device(req)
            key     = self._phones.passkey(device)
            waiting = confirm.current()
            wanted  = str((await _body(req)).get("id", ""))
            if not key:
                return _refuse("este celular ainda não pode confirmar ações")
            if not waiting or waiting["id"] != wanted:
                return _refuse("esse pedido já foi respondido ou venceu")
            return JSONResponse({"ok": True, "credential": key["id"],
                                 "challenge": self._challenges.new(device, wanted)})

        @app.post("/api/confirm")
        async def confirm_ep(req: Request):
            if not _auth(req):
                return _refuse("Unauthorized", 401)
            body   = await _body(req)
            device = _device(req)
            wanted = str(body.get("id", ""))
            if not wanted:
                return _refuse("pedido sem identificação")
            if body.get("accept") is True:
                why = passkey.verify(
                    self._phones.passkey(device), body.get("proof") or {},
                    self._challenges.take(device, wanted), self._secure_url)
                if why:
                    return _refuse(why, 403)
                accepted = True
            else:
                accepted = False     # stopping something needs no proof
            if not confirm.resolve(accepted, wanted):
                return _refuse("esse pedido já foi respondido ou venceu")
            return JSONResponse({"ok": True})

        # ── File sharing ──────────────────────────────────────────────────────

        def _safe_filename(raw: str) -> str:
            name = Path(raw).name                          # strip path components
            name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', name).strip(". ")
            return name or "upload"

        if _UPLOAD_OK:
            @app.post("/api/upload")
            async def upload_file(req: Request, file: UploadFile = FastAPIFile(...)):
                if not _auth(req):
                    return JSONResponse({"error": "Unauthorized"}, status_code=401)

                safe = _safe_filename(file.filename or "upload")
                dest = self._uploads_dir / safe
                stem, suffix = Path(safe).stem, Path(safe).suffix
                counter = 1
                while dest.exists():
                    dest = self._uploads_dir / f"{stem}_{counter}{suffix}"
                    counter += 1

                size = 0
                max_bytes = MAX_UPLOAD_MB * 1024 * 1024
                try:
                    with open(dest, "wb") as fout:
                        while True:
                            chunk = await file.read(65536)
                            if not chunk:
                                break
                            size += len(chunk)
                            if size > max_bytes:
                                fout.close()
                                dest.unlink(missing_ok=True)
                                return JSONResponse(
                                    {"error": f"File too large (max {MAX_UPLOAD_MB} MB)"},
                                    status_code=413,
                                )
                            fout.write(chunk)
                except Exception as exc:
                    try:
                        dest.unlink(missing_ok=True)
                    except Exception:
                        pass
                    return JSONResponse({"error": str(exc)}, status_code=500)

                asyncio.create_task(self.broadcast({
                    "type": "file_received",
                    "name": dest.name,
                    "size": size,
                    "saved_to": str(self._uploads_dir),
                }))
                return JSONResponse({"ok": True, "name": dest.name, "size": size})
        else:
            @app.post("/api/upload")
            async def upload_unavailable(req: Request):
                return JSONResponse(
                    {"error": "File uploads require: pip install python-multipart"},
                    status_code=503,
                )

        @app.get("/api/files")
        async def list_files(req: Request):
            if not _auth(req):
                return JSONResponse({"error": "Unauthorized"}, status_code=401)
            files = []
            try:
                for f in sorted(
                    (p for p in self._uploads_dir.iterdir() if p.is_file()),
                    key=lambda p: p.stat().st_mtime,
                    reverse=True,
                ):
                    files.append({"name": f.name, "size": f.stat().st_size})
            except Exception:
                pass
            return JSONResponse({"files": files})

        @app.get("/uploads/{filename}")
        async def download_file(filename: str, token: str = ""):
            # Auth via query param — browser <a download> can't send custom headers
            tok = token.strip()
            if not _valid(tok):
                return JSONResponse({"error": "Unauthorized"}, status_code=401)
            safe = re.sub(r'[/\\]', '', filename)
            path = self._uploads_dir / safe
            if not path.exists() or not path.is_file():
                return JSONResponse({"error": "Not found"}, status_code=404)
            return FileResponse(str(path), filename=safe)

        @app.websocket("/ws")
        async def ws_ep(websocket: WebSocket, token: str = "",
                        boot: str = "", after: int = 0):
            tok = token.strip()
            # Accepted BEFORE it is refused. Closing an unaccepted socket is an
            # HTTP 403, which a page sees as "connection failed" (1006), exactly
            # like no signal — so it could not tell "log in again" from "wait".
            await websocket.accept()
            if not _valid(tok):
                await websocket.close(code=4001)
                return
            device = self._token_device.get(tok, "")
            # A page that lost signal asks only for what it missed.
            if boot != self._boot:
                after = self._seq - 50
            try:
                await websocket.send_json({
                    "type":       "hello",
                    "boot":       self._boot,
                    "state":      self._state,
                    "secure_url": self._secure_url,
                    "vapid":      self._phones.public_key(),
                    "passkey":    bool(self._phones.passkey(device)),
                    "confirm":    confirm.current(),
                })
                # Until there is nothing left, because more can arrive while
                # these are being sent.
                while missed := [m for m in self._history if m["n"] > after]:
                    for entry in missed:
                        await websocket.send_json(entry)
                    after = missed[-1]["n"]
            except Exception:
                return
            self._clients[websocket] = tok
            try:
                while True:
                    try:
                        data = await websocket.receive_json()
                    except ValueError:
                        continue
                    if not isinstance(data, dict):
                        continue
                    if data.get("type") == "ping":
                        await websocket.send_json({"type": "pong"})
                    elif data.get("type") == "phone":
                        self._phone_status[device] = _clean_battery(data)
                    elif data.get("type") == "media" and data.get("action") in _MEDIA_KEYS:
                        why = await asyncio.to_thread(self._press_media, data["action"])
                        if why:
                            await websocket.send_json({"type": "sys", "text": why})
                    elif data.get("type") == "command":
                        enc = data.get("enc", "")
                        t   = self._decrypt(tok, enc) if enc else (data.get("text") or "").strip()
                        if t:
                            await self._command_queue.put(t)
                            if self._wake_callback:
                                self._wake_callback()
            except (WebSocketDisconnect, RuntimeError):
                pass                       # RuntimeError: closed from this side
            finally:
                self._clients.pop(websocket, None)

        return app

    # ── serve ─────────────────────────────────────────────────────────────

    async def _serve_redirector(self) -> None:
        """A plain-HTTP listener whose only job is to send people to HTTPS.

        THE PROBLEM THIS SOLVES, WHICH LOOKED LIKE THE SERVER BEING DOWN
            Type `192.168.1.108:8000` into a phone browser and it tries HTTP.
            The TLS server accepts the connection, finds no handshake and
            closes it — which Chrome reports as "This site can't be reached,
            192.168.1.108 refused to connect". The server is running perfectly
            and the user is told it is off.

            The port that used to sit here was a SECOND HTTPS server, added on
            the belief that browsers upgrade a bare `ip:port` to https. Some
            do. Android Chrome does not, so the second port had exactly the
            same failure as the first.

        So this speaks HTTP, and answers everything with a redirect to the same
        path on the HTTPS port. Typing the address by hand now works, which is
        what people do when a QR code is inconvenient.
        """
        from fastapi.responses import RedirectResponse

        bounce = FastAPI(docs_url=None, redoc_url=None)

        @bounce.get("/{path:path}")
        async def _to_https(path: str, request: Request):
            query = f"?{request.url.query}" if request.url.query else ""
            return RedirectResponse(
                f"https://{self._ip}:{SECURE_PORT}/{path}{query}",
                status_code=307)

        cfg = uvicorn.Config(bounce, host="0.0.0.0", port=PORT,
                             log_level="warning", use_colors=False)
        print(f"[Dashboard] Type by hand:  {self._ip}:{PORT}  "
              f"(sends you to the secure page)")
        await uvicorn.Server(cfg).serve()

    async def serve(self) -> None:
        """Run the dashboard, and if it cannot run, say so where people look.

        This is a background task: an exception here goes nowhere, and the
        pairing panel went on drawing a QR code for a server that had died at
        startup. `_bind_error` is what that panel shows."""
        try:
            await self._serve()
        except (Exception, SystemExit) as e:   # uvicorn exits when it can't start
            self._bind_error = (f"O painel do celular não está no ar "
                                f"({type(e).__name__}: {str(e)[:120]}). "
                                f"Reinicie o JARVIS.")
            print(f"[Dashboard] {self._bind_error}")

    async def _serve(self) -> None:
        if not _DEPS_OK:
            print("[Dashboard] fastapi/uvicorn not installed — dashboard disabled.")
            print("[Dashboard] Run:  pip install fastapi 'uvicorn[standard]' cryptography")
            return

        self._loop = asyncio.get_running_loop()

        # Firewall setup runs in a thread — uvicorn starts immediately,
        # no waiting for UAC dialogs or subprocess timeouts.
        # Both ports, one pass, one prompt.
        asyncio.get_event_loop().run_in_executor(
            None, _ensure_network_access, PORT, SECURE_PORT)

        # Only make a certificate if HTTPS was actually asked for. Generating
        # one nobody uses just leaves a private key on disk.
        try:
            import json as _json
            with open(BASE_DIR / "config" / "api_keys.json", "r",
                      encoding="utf-8") as f:
                if _json.load(f).get("dashboard_https"):
                    _ensure_certs()
        except Exception:
            pass

        use_ssl  = self._ssl_enabled()
        ssl_key  = BASE_DIR / "config" / "certs" / "jarvis.key"
        ssl_cert = BASE_DIR / "config" / "certs" / "jarvis.crt"

        # TLS IS WANTED, BUT NOT AT THE COST OF NOT STARTING.
        #
        # An earlier version returned here when certificates could not be made,
        # on the argument that serving a remote-control channel in clear is a
        # different product. The argument is right and the behaviour was wrong:
        # a dashboard that does not start is not more secure, it is absent, and
        # the user is left with "refused to connect" and nothing to act on.
        #
        # So: HTTPS whenever it can be had — which is almost always, since the
        # certificate is generated locally on first run — and plain HTTP with a
        # loud, repeated warning when it cannot. The page keeps working either
        # way; without a secure context it simply cannot encrypt, and it says
        # so on screen rather than pretending.
        if use_ssl:
            asyncio.create_task(self._serve_redirector())
        else:
            print("[Dashboard] Plain HTTP on your local network. Commands are "
                  "not encrypted; the pairing key still gates access.")
            print('[Dashboard] For HTTPS set "dashboard_https": true in '
                  'config/api_keys.json (your phone will ask you to trust the '
                  'certificate once).')

        cfg = uvicorn.Config(
            self.app, host="0.0.0.0",
            port=SECURE_PORT if use_ssl else PORT, log_level="warning",
            use_colors=False,   # None makes it ask sys.stdout, which may be None
            **({"ssl_keyfile": str(ssl_key), "ssl_certfile": str(ssl_cert)}
               if use_ssl else {}),
        )

        # CAN THIS PORT ACTUALLY BE TAKEN?
        #
        # uvicorn raises when the port is busy, and under pythonw.exe there is
        # no console for that to be seen in — so a second JARVIS, or anything
        # else already on 8000, produced a dashboard that was silently dead
        # while the HUD went on showing a QR code pointing at it. The phone
        # then reports ERR_CONNECTION_REFUSED, which is true and impossible to
        # act on.
        #
        # Asking first costs a millisecond and turns that into a sentence.
        import os as _os
        import socket as _socket
        # No SO_REUSEADDR. On Windows that option lets a second socket bind a
        # port another socket already holds — which is exactly the condition
        # being tested for, so setting it made the probe always succeed.
        _probe = _socket.socket()
        if _os.name != "nt":
            # Elsewhere the option means something else: only that connections
            # from the previous run, still winding down, do not count as "in
            # use". Without it, restarting JARVIS left the phone locked out for
            # a minute.
            _probe.setsockopt(_socket.SOL_SOCKET, _socket.SO_REUSEADDR, 1)
        try:
            _probe.bind(("0.0.0.0", SECURE_PORT if use_ssl else PORT))
        except OSError as exc:
            _probe.close()
            self._bind_error = (
                f"port {SECURE_PORT if use_ssl else PORT} is already in use — "
                f"another copy of JARVIS is probably running. Close it and "
                f"restart, or the phone dashboard will stay unreachable "
                f"({exc.__class__.__name__})")
            print(f"[Dashboard] {self._bind_error}")
            return
        _probe.close()

        print(f"[Dashboard] {self.get_url()}")
        print("[Dashboard] Press 'Remote Control' in JARVIS UI to get the QR code.")
        self.refresh_tunnel()
        await uvicorn.Server(cfg).serve()
