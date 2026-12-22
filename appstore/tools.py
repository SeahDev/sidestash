"""Run ipatool and UnfairPlay without letting a secret reach their arguments,
their environment, a log or an error message."""
import json
import os
import pty
import re
import select
import signal
import subprocess
import sys
import termios
import threading
import time
import tty
from pathlib import Path

IPATOOL = os.environ.get("IPATOOL", "/opt/tools/ipatool")
UNFAIRPLAY = os.environ.get("UNFAIRPLAY", "/opt/tools/unfairplay")
PROMPT = b"enter passphrase to unlock"
LOGIN_LIMIT = 20 * 60       # an abandoned login would keep everything else waiting

# Every failure becomes one of these. What the tools printed is never passed on.
MESSAGES = {
    "locked": "The App Store container is locked. Open its console and run: appstore unlock",
    "needs_model": "Import your UnfairPlay file first. The README has the command.",
    "needs_login": "Apple wants you to sign in again. Open the App Store container's console and run: appstore login",
    "not_owned": "Your Apple account doesn't have this app yet. Tick the box to add it, if it's free.",
    "paid": "This is a paid app your Apple account doesn't own. Only free apps can be added.",
    "not_found": "The App Store doesn't have this app in your account's country.",
    "model_mismatch": "The UnfairPlay file doesn't match the signed-in Apple account. Make a new one on your Mac and import it.",
    "no_space": "There isn't enough free space on the server.",
    "busy": "The App Store container is busy with something else. Try again in a moment.",
    "timeout": "It took too long, so it was stopped. Try again.",
    "network": "The App Store container couldn't reach Apple.",
    "apple_changed": "Apple's answer wasn't understood. ipatool probably needs an update; use Upload .ipa for now.",
    "account_data_found": "The decrypted app didn't pass the safety check, so it was deleted.",
    "cancelled": "Cancelled.",
    "failed": "Something went wrong. Use Upload .ipa for now.",
}

# ipatool's error text (from its source) -> our code. First match wins.
IPATOOL_ERRORS = [
    ("license is required", "not_owned"), ("purchasing paid apps", "paid"), ("app not found", "not_found"),
    ("password token is expired", "needs_login"), ("auth code", "needs_login"), ("2fa", "needs_login"),
    ("invalid credentials", "needs_login"), ("failed to get account", "needs_login"),
    ("no space left", "no_space"), ("no such host", "network"), ("connection refused", "network"),
    ("network is unreachable", "network"), ("deadline exceeded", "timeout"), ("timeout", "timeout"),
    ("invalid response", "apple_changed"), ("unexpected response", "apple_changed"),
    ("unsupported import", "apple_changed"), ("kbsync", "apple_changed"), ("received error", "apple_changed"),
]


class ToolError(Exception):
    def __init__(self, code: str):
        self.code = code
        super().__init__(MESSAGES[code])


def _env(home: Path) -> dict:
    """Only what the tools need: not our token, and nothing secret."""
    return {"HOME": str(home), "PATH": "/usr/bin:/bin", "TERM": "xterm", "LANG": "C.UTF-8",
            "XDG_CACHE_HOME": os.environ.get("XDG_CACHE_HOME", "/data/cache"),
            "TMPDIR": os.environ.get("TMPDIR", "/tmp")}


def kill(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    proc.wait()


def _start(argv: list[str], home: Path, **kw) -> subprocess.Popen:
    return subprocess.Popen(argv, env=_env(home), cwd="/", start_new_session=True, close_fds=True, **kw)


def ipatool(args: list[str], home: Path, timeout: float, cancel: threading.Event | None = None) -> dict:
    """Run one ipatool command and return its result line.

    ipatool only takes its keyring passphrase as an argument, which other
    processes could read, or typed at a terminal. So it gets a terminal.
    """
    passphrase = (home / "keyring-pass").read_bytes()
    master, slave = pty.openpty()
    out_r, out_w = os.pipe()
    try:
        proc = _start([IPATOOL, "--format", "json", *args], home, stdin=slave, stderr=slave, stdout=out_w)
    except BaseException:
        os.close(master), os.close(out_r)
        raise
    finally:
        os.close(slave), os.close(out_w)
    out, seen, deadline, fds = b"", b"", time.monotonic() + timeout, [master, out_r]
    try:
        while out_r in fds:
            if cancel and cancel.is_set():
                raise ToolError("cancelled")
            if time.monotonic() > deadline:
                raise ToolError("timeout")
            for fd in select.select(fds, [], [], 0.5)[0]:
                try:
                    data = os.read(fd, 65536)
                except OSError:   # Linux reports the far end of a terminal closing as an error
                    data = b""
                if not data:
                    fds.remove(fd)
                elif fd == out_r:
                    out = (out + data)[-(4 << 20):]
                else:
                    seen = (seen + data)[-4096:]
                    if PROMPT in seen:
                        seen = b""
                        os.write(master, passphrase + b"\r")
        proc.wait(timeout=30)
    except subprocess.TimeoutExpired:
        raise ToolError("timeout") from None
    finally:
        kill(proc)
        os.close(master), os.close(out_r)
    results = []
    for m in re.finditer(rb'\{"level".*', out):   # a progress bar may share the line
        try:
            results.append(json.loads(m.group(0)))
        except ValueError:
            pass
    good = next((r for r in reversed(results) if r.get("success") is True), None)
    if proc.returncode == 0 and good:
        return good
    text = " ".join(str(r.get("error", "")) for r in results).lower()
    raise ToolError(next((code for part, code in IPATOOL_ERRORS if part in text), "failed"))


class _Screen:
    """Passes ipatool's output on, minus the keyring prompt and its row of stars. The prompt
    may arrive in pieces, so an ending that could be its start is held back."""

    def __init__(self):
        self.held, self.shown, self.hiding = b"", 0, False   # shown: how much of held is already on screen

    def feed(self, data: bytes) -> tuple[bytes, int]:
        """What to show now, and how many prompts to answer."""
        self.held += data
        out, answers = b"", 0
        while True:
            if self.hiding:
                if b"\r\n" not in self.held:
                    return out, answers
                self.held, self.hiding = self.held.split(b"\r\n", 1)[1], False
            if PROMPT not in self.held:
                break
            at = self.held.index(PROMPT)
            out += self.held[self.shown:at]
            self.held, self.shown, self.hiding = self.held[at:], 0, True
            answers += 1
        part = next((n for n in range(min(len(PROMPT) - 1, len(self.held)), 0, -1) if PROMPT.startswith(self.held[-n:])), 0)
        end = len(self.held) - part
        out += self.held[self.shown:end]
        self.held, self.shown = self.held[end:], max(self.shown - end, 0)
        return out, answers

    def idle(self) -> bytes:
        """Nothing more came, so show what was held back, but still remember it."""
        if self.hiding:
            return b""
        out, self.shown = self.held[self.shown:], len(self.held)
        return out


def ipatool_login(home: Path) -> bool:
    """`ipatool auth login` on the user's own terminal. They type the Apple ID, password
    and code straight into it; only the keyring passphrase is answered for them."""
    passphrase = (home / "keyring-pass").read_bytes()
    stdin, stdout = sys.stdin.fileno(), sys.stdout.fileno()
    pid, master = pty.fork()
    if pid == 0:
        try:
            os.chdir("/")
            os.execve(IPATOOL, [IPATOOL, "auth", "login"], _env(home))
        finally:
            os._exit(127)
    old, screen, status = None, _Screen(), None
    deadline = time.monotonic() + LOGIN_LIMIT
    try:
        old = termios.tcgetattr(stdin)
        tty.setraw(stdin)
        while time.monotonic() < deadline:
            ready = select.select([master, stdin], [], [], 0.2)[0]
            if not ready:
                os.write(stdout, screen.idle())
            if stdin in ready:
                try:
                    typed = os.read(stdin, 4096)
                except OSError:
                    typed = b""
                if not typed:   # the console window was closed
                    return False
                os.write(master, typed)
            if master in ready:
                try:
                    data = os.read(master, 4096)
                except OSError:
                    data = b""
                if not data:
                    os.write(stdout, screen.idle())
                    break
                show, answers = screen.feed(data)
                os.write(stdout, show)
                os.write(master, (passphrase + b"\r") * answers)
        end = min(deadline, time.monotonic() + 10)
        while status is None and time.monotonic() < end:
            done, code = os.waitpid(pid, os.WNOHANG)
            if done:
                status = code
            else:
                time.sleep(0.05)
        return status is not None and os.waitstatus_to_exitcode(status) == 0
    finally:
        try:
            if status is None:
                try:
                    os.killpg(pid, signal.SIGKILL)   # it leads its own session
                except (ProcessLookupError, PermissionError):
                    pass
                os.waitpid(pid, 0)
            os.close(master)
        finally:
            if old:
                termios.tcsetattr(stdin, termios.TCSADRAIN, old)


def _unfairplay(args: list[str], home: Path, timeout: float, cancel=None) -> tuple[int, str, str]:
    proc = _start([UNFAIRPLAY, *args], home, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    deadline = time.monotonic() + timeout
    try:
        while True:
            try:
                out, err = proc.communicate(timeout=0.5)
                return proc.returncode, out.decode(errors="replace"), err.decode(errors="replace")
            except subprocess.TimeoutExpired:
                if cancel and cancel.is_set():
                    raise ToolError("cancelled") from None
                if time.monotonic() > deadline:
                    raise ToolError("timeout") from None
    finally:
        kill(proc)


def model_user(model: Path, home: Path) -> str | None:
    """The account part of a model's selector, or None if UnfairPlay can't read the model."""
    _, out, _ = _unfairplay(["doctor", "--model", str(model)], home, 60)
    try:
        models = json.loads(out).get("models") or []
    except ValueError:
        return None
    m = re.fullmatch(r"([0-9a-f]{8}):[0-9a-f]{8}", (models[0].get("selector_id") or "").lower()) if len(models) == 1 else None
    return m.group(1) if m else None


def login_user(home: Path) -> str | None:
    """The same thing for the signed-in account: the low 32 bits of its numeric ID,
    which ipatool's cookie names end in. None if it can't be told."""
    try:
        text = (home / ".ipatool" / "cookies").read_text(errors="replace")
    except FileNotFoundError:
        return None
    ids = set(re.findall(r'"Name":\s*"mz_at[a-z0-9_]*-(\d{5,20})"', text))
    return f"{int(ids.pop()) & 0xFFFFFFFF:08x}" if len(ids) == 1 else None


def decrypt(src: Path, dst: Path, home: Path, cancel=None) -> None:
    report = dst.with_suffix(".json")
    try:
        code, out, err = _unfairplay(
            ["decrypt", "--input", str(src), "--output", str(dst), "--report", str(report),
             "--model", str(home / "model.bin"), "--strip-account-data"], home, 20 * 60, cancel)
    finally:
        report.unlink(missing_ok=True)
    if code != 0:
        if "bound to selector" in err:
            raise ToolError("model_mismatch")
        raise ToolError("no_space" if "no space left" in err else "failed")
    try:
        stripped = json.loads(out).get("AccountDataStripped") is True
    except ValueError:
        stripped = False
    if not stripped:
        raise ToolError("account_data_found")
