"""The dashboard password, kept only as a slow hash in /data/admin.json.

Until one is chosen in the dashboard, ADMIN_PASSWORD from the environment is used. Once the
file exists, ADMIN_PASSWORD is ignored, so the password isn't readable anywhere. That matters
because the same password may open the App Store vault. To start over, delete the file.
"""
import contextlib
import hashlib
import json
import logging
import os
import secrets

from .store import DATA_DIR

FILE = DATA_DIR / "admin.json"
FROM_ENV = os.environ.get("ADMIN_PASSWORD", "")
MIN, MAX = 12, 1024
VERSION = 1      # of the file, and so of COST
# As slow to guess as the vault's own (appstore/vault.py): the easier of the two would be the one to attack.
COST = {"n": 2**17, "r": 8, "p": 1}

log = logging.getLogger("password")


def _hash(password: str, salt: bytes) -> bytes:
    """Takes 128 MB, so main.py only does one at a time."""
    return hashlib.scrypt(password.encode(), salt=salt, dklen=32, maxmem=256 << 20, **COST)


def is_saved() -> bool:
    """Only a file that's certainly not there counts as not saved: a disk error must not bring ADMIN_PASSWORD back."""
    try:
        os.lstat(FILE)
    except FileNotFoundError:
        return False
    except OSError:
        pass
    return True


def _saved() -> tuple[bytes, bytes] | None:
    """The saved salt and hash. ValueError if they're damaged: that must never bring ADMIN_PASSWORD back."""
    if not is_saved():
        return None
    try:
        d = json.loads(FILE.read_text())
        salt, hash_ = bytes.fromhex(d["salt"]), bytes.fromhex(d["hash"])
        if d["v"] != VERSION or len(salt) != 16 or len(hash_) != 32:
            raise ValueError
        return salt, hash_
    except (OSError, ValueError, KeyError, TypeError) as e:
        log.error("%s can't be read (%s), so nobody can sign in. Delete it to go back to ADMIN_PASSWORD.", FILE, type(e).__name__)
        raise ValueError from None


def is_set() -> bool:
    return is_saved() or bool(FROM_ENV)


def matches(password: str) -> bool:
    try:
        saved = _saved()
        if not saved:
            return bool(FROM_ENV) and secrets.compare_digest(password.encode(), FROM_ENV.encode())
        return len(password) <= MAX and secrets.compare_digest(_hash(password, saved[0]), saved[1])
    except ValueError:      # a damaged file, or text that can't be encoded
        return False


def fingerprint() -> str:
    """Changes with the password, so sign-ins signed with it end. ValueError if there's none to go by."""
    saved = _saved()
    if saved:
        return saved[0].hex() + saved[1].hex()
    if not FROM_ENV:
        raise ValueError
    return FROM_ENV


def write_private(path, text: str) -> None:
    """Replace a file in one step, so an interrupted save leaves the old one whole."""
    tmp = path.with_suffix(f".{secrets.token_hex(4)}.tmp")
    try:
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    with contextlib.suppress(OSError):     # it's in place by now; this makes it outlast a power cut
        d = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(d)
        finally:
            os.close(d)


def save(password: str) -> None:
    salt = secrets.token_bytes(16)
    write_private(FILE, json.dumps({"v": VERSION, "salt": salt.hex(), "hash": _hash(password, salt).hex()}))
