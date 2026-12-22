"""`appstore <command>`, run in the container's console."""
import base64
import getpass
import json
import os
import socket
import sys
from pathlib import Path

from . import tools
from .vault import MIN_PASSPHRASE

SOCKET = Path(os.environ.get("RUN_DIR", "/run/appstore")) / "console.sock"
HELP = """Usage: appstore <command>

  setup         Choose a passphrase and create the encrypted vault
  import-model  Read an UnfairPlay file from standard input
  login         Sign in to your Apple account
  unlock        Open the vault (it locks after an hour, and after every restart)
  lock          Close the vault now
  passphrase    Change the vault's passphrase
  status        Show what's set up
  forget        Delete the vault, with the login and UnfairPlay file in it"""
STATES = {
    "no_vault": "Not set up. Run: appstore setup", "locked": "Locked. Run: appstore unlock",
    "needs_model": "Unlocked. Next, import your UnfairPlay file from your Mac.",
    "needs_login": "Unlocked. Next, run: appstore login", "ready": "Unlocked and ready.",
}


class Daemon:
    def __init__(self):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.connect(str(SOCKET))
        self.file = self.sock.makefile("rb")

    def ask(self, cmd: str, **kw) -> dict:
        self.sock.sendall(json.dumps({"cmd": cmd, **kw}).encode() + b"\n")
        reply = json.loads(self.file.readline() or b'{"error": "The container stopped answering."}')
        if reply.get("error"):
            sys.exit(reply["error"])
        return reply


def terminal() -> None:
    if not sys.stdin.isatty():
        sys.exit("This needs a terminal: use docker exec -it, or the container's Console in Unraid.")


def main(argv: list[str]) -> None:
    cmd = argv[0] if len(argv) == 1 else ""
    if cmd not in ("setup", "import-model", "login", "unlock", "lock", "passphrase", "status", "forget"):
        sys.exit(HELP)
    os.umask(0o077)
    try:
        d = Daemon()
    except OSError:
        sys.exit("The App Store service isn't running. Check the container's log.")

    if cmd == "status":
        s = d.ask("status")
        print(STATES[s["state"]])
        if s["mac_changed"]:
            print("The container's MAC address changed since you signed in. Apple may ask you to sign in again.")
    elif cmd == "setup":
        terminal()
        if d.ask("status")["state"] != "no_vault":
            sys.exit("There's already a vault. Run 'appstore forget' first if you want to start again.")
        print(f"Choose a passphrase of at least {MIN_PASSPHRASE} characters. It can't be recovered, so save it in a password manager.")
        first = getpass.getpass("Passphrase: ")
        if getpass.getpass("Again: ") != first:
            sys.exit("Those didn't match. Nothing was created.")
        d.ask("setup", passphrase=first)
        print("The vault is ready and unlocked. Next, import your UnfairPlay file from your Mac.")
    elif cmd == "unlock":
        terminal()
        d.ask("unlock", passphrase=getpass.getpass("Passphrase: "))
        print(STATES[d.ask("status")["state"]])
    elif cmd == "passphrase":
        terminal()
        old, new = getpass.getpass("Current passphrase: "), getpass.getpass("New passphrase: ")
        if getpass.getpass("Again: ") != new:
            sys.exit("Those didn't match. Nothing was changed.")
        d.ask("passphrase", old=old, new=new)
        print("Changed.")
    elif cmd == "lock":
        d.ask("lock")
        print("Locked.")
    elif cmd == "import-model":
        if sys.stdin.isatty():
            sys.exit("Send the file from your Mac, as the README shows. Don't paste it here.")
        d.ask("import-model", model=base64.b64encode(sys.stdin.buffer.read((1 << 20) + 1)).decode())
        print("UnfairPlay file imported.")
    elif cmd == "login":
        terminal()
        home = d.ask("login-begin")["home"]
        ok = False
        try:
            ok = tools.ipatool_login(Path(home))
        finally:
            warning = d.ask("login-end", ok=ok).get("warning")
        if not ok:
            sys.exit("Not signed in. Any earlier sign-in was kept.")
        print(warning or "Signed in.")
    elif cmd == "forget":
        terminal()
        if input("This deletes the saved login and UnfairPlay file here. Type DELETE to go on: ").strip() != "DELETE":
            sys.exit("Nothing was deleted.")
        d.ask("forget")
        print("Deleted.")


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except (KeyboardInterrupt, EOFError):
        sys.exit("\nStopped.")
