#!/usr/bin/env python3
"""Stands in for ipatool: same prompts, same output shape. FAKE.json in HOME's parent steers it."""
import json, os, sys, termios, tty, plistlib, zipfile, time
from pathlib import Path
home = Path(os.environ["HOME"]); steer = json.loads((home.parent / "FAKE.json").read_text())
state = home / ".ipatool"; state.mkdir(exist_ok=True)
with open(home.parent / "seen.log", "a") as f:
    f.write(json.dumps([sys.argv, dict(os.environ)]) + "\n")
def ask(prompt, masked=True):
    old = termios.tcgetattr(0)
    if masked: tty.setraw(0)
    os.write(2, prompt.encode()); got = b""
    while (c := os.read(0, 1)) not in (b"\r", b"\n"):
        got += c
        if masked: os.write(2, b"*")
    termios.tcsetattr(0, termios.TCSANOW, old); os.write(2, b"\r\n")
    return got.decode()
def fail(text):
    print(json.dumps({"level": "error", "error": text + " SECRET-DETAIL", "success": False})); sys.exit(1)
a = sys.argv[1:]
if a[:2] == ["auth", "login"]:
    email = ask("enter Apple ID: ", False); pw = ask("enter password: ")
    assert ask(f"enter passphrase to unlock {state} (this is separate): ") == (home / "keyring-pass").read_text()
    if pw != "right": print("ERR invalid credentials"); sys.exit(1)
    (state / "account").write_text(email); (state / "cookies").write_text(json.dumps([{"Name": f"mz_at_ssl-{steer['dsid']}", "Value": "x"}]))
    print("INF success=true"); sys.exit(0)
assert a[:2] == ["--format", "json"]; a = a[2:]
assert ask("enter passphrase to unlock x: ") == (home / "keyring-pass").read_text()
if steer.get("error"): fail(steer["error"])
if steer.get("hang"): time.sleep(60)
(state / "account").write_text("refreshed")
if a[0] == "list-versions": r = {"externalVersionIdentifiers": [str(i) for i in range(1, 21)]}
elif a[0] == "get-version-metadata": r = {"displayVersion": "1." + a[-1], "releaseDate": "2026-01-02T00:00:00Z"}
else:
    with zipfile.ZipFile(a[a.index("-o") + 1], "w") as z:
        z.writestr("iTunesMetadata.plist", plistlib.dumps({"apple-id": "Me@Example.com", "userName": "Me@Example.com"}))
        z.writestr("Payload/A.app/A", b"x")
    r = {"purchased": "--purchase" in a}
sys.stdout.write("\rdownloading 100%\r"); print(json.dumps({"level": "info", **r, "success": True}))
