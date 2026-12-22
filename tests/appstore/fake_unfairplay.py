#!/usr/bin/env python3
import json, os, sys, zipfile
from pathlib import Path
a = sys.argv[1:]; home = Path(os.environ["HOME"]); steer = json.loads((home.parent / "FAKE.json").read_text())
arg = lambda n: a[a.index(n) + 1]
if a[0] == "doctor":
    t = Path(arg("--model")).read_text()
    print(json.dumps({"models": [{"selector_id": t}]} if ":" in t else {"errors": ["bad"]})); sys.exit(0)
assert "--strip-account-data" in a
if steer.get("mismatch"): print("error: enrollment model is bound to selector 1, but IPA has 2", file=sys.stderr); sys.exit(1)
with zipfile.ZipFile(arg("--output"), "w") as z: z.writestr("Payload/A.app/A", steer.get("leak", "clean"))
Path(arg("--report")).write_text("{}")
print(json.dumps({"AccountDataStripped": True}))
