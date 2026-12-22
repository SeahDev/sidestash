"""The dashboard password, kept only as a slow hash in /data/admin.json.

Until one is chosen in the dashboard, ADMIN_PASSWORD from the environment is used. Once the
file exists, ADMIN_PASSWORD is ignored, so the password isn't readable anywhere. That matters
because the same password may open the App Store vault. To start over, delete the file.
"""
import hashlib
import json
import logging
import os
import secrets
import threading

from .store import DATA_DIR

FILE = DATA_DIR / "admin.json"
FROM_ENV = os.environ.get("ADMIN_PASSWORD", "")
MIN, MAX = 12, 1024
# As slow to guess as the vault's own (appstore/vault.py): the easier of the two would be the one to attack.
COST = {"n": 2**17, "r": 8, "p": 1}

log = logging.getLogger("password")
_one = threading.Lock()      # each check takes 128 MB, so one at a time


def _hash(password: str, salt: bytes, cost: dict) -> bytes:
    with _one:
        return hashlib.scrypt(password.encode(), salt=salt, dklen=32, maxmem=256 << 20, **cost)


def _saved() -> dict | None:
    """The saved hash. A damaged file raises ValueError: it must never bring ADMIN_PASSWORD back."""
    try:
        d = json.loads(FILE.read_text())
        return {"salt": bytes.fromhex(d["salt"]), "hash": bytes.fromhex(d["hash"]), "cost": {k: int(d[k]) for k in COST}}
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError) as e:
        log.error("%s can't be read (%s), so nobody can sign in. Delete it to go back to ADMIN_PASSWORD.", FILE, type(e).__name__)
        raise ValueError from None


def is_saved() -> bool:
    return FILE.exists()


def is_set() -> bool:
    return is_saved() or bool(FROM_ENV)


def matches(password: str) -> bool:
    if len(password) > MAX:
        return False
    try:
        saved = _saved()
        if not saved:
            return bool(FROM_ENV) and secrets.compare_digest(password.encode(), FROM_ENV.encode())
        return secrets.compare_digest(_hash(password, saved["salt"], saved["cost"]), saved["hash"])
    except ValueError:      # a damaged file, or text that can't be encoded
        return False


def fingerprint() -> str:
    """Changes with the password, so sign-ins signed with it end. ValueError if there's none to go by."""
    saved = _saved()
    if saved:
        return saved["hash"].hex()
    if not FROM_ENV:
        raise ValueError
    return FROM_ENV


def save(password: str) -> None:
    """Replace the file in one step, so an interrupted save leaves the old password working."""
    salt = secrets.token_bytes(16)
    body = json.dumps({"salt": salt.hex(), "hash": _hash(password, salt, COST).hex(), **COST})
    tmp = FILE.with_suffix(".tmp")
    tmp.unlink(missing_ok=True)
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
        f.write(body)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, FILE)
