"""Off-site backups: an encrypted copy of each daily backup, written to a folder the Owner picks (a USB drive, a NAS,
or a cloud-synced folder such as OneDrive, Google Drive or Dropbox).

Each copy is a .fmpbak file: the database, compressed and encrypted with AES-256-GCM under a key made from the
Owner's passphrase (scrypt). Without the passphrase the file can't be read; with it, System → Off-site backups →
"Decrypt a backup" (or `python -m fmpro.offsite <file.fmpbak> <out.db>`) turns it back into a fleet.db.

The key lives in data/offsite_key.json on this PC only: not in the database, so it isn't inside the backups, the move
file or the copies themselves. The passphrase itself is never stored or logged. The newest `offsite_keep` copies in
the folder are kept; files the program didn't write are never touched.

File layout: MAGIC | salt (16) | nonce prefix (8) | chunks. A chunk is: final flag (1) | length (4, big-endian) |
AES-GCM(zlib(up to 4 MiB of the database)). Each chunk's nonce is the prefix + its index, and the header, index and
final flag are authenticated, so a chunk can't be dropped, reordered or cut off without the decryption failing.
"""
import base64
import json
import logging
import os
import re
import struct
import sys
import tempfile
import time
import zlib

from . import db

log = logging.getLogger("fmpro.backup")
MAGIC = b"FMPBAK1\n"
CHUNK = 4 * 1024 * 1024
KEEP_DEFAULT = 10
MIN_PASS = 8
_NAME = re.compile(r"^fleet-offsite-\d{8}-\d{6}\.fmpbak$")


class BadFile(Exception):
    """Not an off-site backup, the wrong passphrase, or a damaged file."""


# ------------------------------------------------------------------------------------------------ the key
def _key_path():
    return os.path.join(os.path.dirname(db.DB_PATH), "offsite_key.json")


def _derive(passphrase, salt):
    from cryptography.hazmat.primitives.kdf.scrypt import Scrypt
    return Scrypt(salt=salt, length=32, n=2 ** 15, r=8, p=1).derive(passphrase.encode("utf-8"))


def set_passphrase(passphrase):
    """Make the key from a new passphrase and keep it (key file only, never the passphrase)."""
    salt = os.urandom(16)
    key = _derive(passphrase, salt)
    path = _key_path()
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"v": 1, "salt": base64.b64encode(salt).decode(), "key": base64.b64encode(key).decode(),
                   "set_at": time.time()}, f)
    os.replace(tmp, path)


def _key():
    """(salt, key) or None when no passphrase has been set."""
    try:
        with open(_key_path(), encoding="utf-8") as f:
            k = json.load(f)
        return base64.b64decode(k["salt"]), base64.b64decode(k["key"])
    except (OSError, ValueError, KeyError):
        return None


def has_key():
    return _key() is not None


def key_set_at():
    try:
        with open(_key_path(), encoding="utf-8") as f:
            return json.load(f).get("set_at")
    except (OSError, ValueError):
        return None


# ------------------------------------------------------------------------------------------------ encrypt / decrypt
def _aad(header, index, final):
    return header + struct.pack(">IB", index, 1 if final else 0)


def encrypt_file(src, dst, salt, key):
    """Write src encrypted to dst (via a temporary file, so a half-written copy never has the final name)."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    aes = AESGCM(key)
    prefix = os.urandom(8)
    header = MAGIC + salt + prefix
    tmp = dst + ".part"
    try:
        with open(src, "rb") as fin, open(tmp, "wb") as fout:
            fout.write(header)
            index, block = 0, fin.read(CHUNK)
            while True:
                nxt = fin.read(CHUNK) if block else b""
                final = not nxt
                ct = aes.encrypt(prefix + struct.pack(">I", index), zlib.compress(block, 6), _aad(header, index, final))
                fout.write(struct.pack(">BI", 1 if final else 0, len(ct)))
                fout.write(ct)
                if final:
                    break
                index, block = index + 1, nxt
        os.replace(tmp, dst)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def decrypt_file(src, dst, passphrase=None, key=None):
    """Turn a .fmpbak back into the database file. Raises BadFile on the wrong passphrase or a damaged file."""
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    with open(src, "rb") as fin:
        header = fin.read(len(MAGIC) + 24)
        if len(header) < len(MAGIC) + 24 or not header.startswith(MAGIC):
            raise BadFile("This isn't a Fleet Manager Pro off-site backup (.fmpbak).")
        salt, prefix = header[len(MAGIC):len(MAGIC) + 16], header[len(MAGIC) + 16:]
        aes = AESGCM(key if key is not None else _derive(passphrase or "", salt))
        with open(dst, "wb") as fout:
            index = 0
            while True:
                head = fin.read(5)
                if len(head) < 5:
                    raise BadFile("The file is cut short: it was damaged or only partly copied.")
                final, n = struct.unpack(">BI", head)
                if n > CHUNK * 2 + 1024:
                    raise BadFile("The file is damaged.")
                ct = fin.read(n)
                if len(ct) < n:
                    raise BadFile("The file is cut short: it was damaged or only partly copied.")
                try:
                    block = aes.decrypt(prefix + struct.pack(">I", index), ct, _aad(header, index, bool(final)))
                except InvalidTag:
                    raise BadFile("Wrong passphrase, or the file is damaged.") from None
                fout.write(zlib.decompress(block))
                if final:
                    if fin.read(1):
                        raise BadFile("The file is damaged.")
                    return
                index += 1


# ------------------------------------------------------------------------------------------------ the folder
def enabled():
    return db.setting("offsite_backup", "0") == "1"


def folder():
    return (db.setting("offsite_dir", "") or "").strip()


def keep():
    try:
        return max(1, min(100, int(float(db.setting("offsite_keep", str(KEEP_DEFAULT)) or KEEP_DEFAULT))))
    except ValueError:
        return KEEP_DEFAULT


def check_folder(path):
    """An error message for a folder that can't be used, or None. Creates it when it doesn't exist."""
    from .insights import backup_dir
    if not path:
        return "Enter the folder to send the copies to."
    if not os.path.isabs(path):
        return "Enter the folder's full path, for example D:\\Backups or C:\\Users\\you\\OneDrive\\Fleet backups."
    data = os.path.normcase(os.path.abspath(os.path.dirname(db.DB_PATH)))
    p = os.path.normcase(os.path.abspath(path))
    if p == data or p.startswith(data + os.sep) or p == os.path.normcase(os.path.abspath(backup_dir())):
        return "Pick a folder outside the program's data folder: an off-site copy should survive losing this one."
    try:
        os.makedirs(path, exist_ok=True)
        probe = os.path.join(path, f".fmp-write-test-{os.getpid()}")
        with open(probe, "wb") as f:
            f.write(b"ok")
        os.remove(probe)
    except OSError as e:
        return f"Fleet Manager Pro can't write to that folder ({e.strerror or e})."
    return None


def list_copies(path=None):
    path = path or folder()
    if not path or not os.path.isdir(path):
        return []
    out = []
    for f in os.listdir(path):
        p = os.path.join(path, f)
        if _NAME.match(f) and os.path.isfile(p):
            out.append({"name": f, "size": os.path.getsize(p), "t": os.path.getmtime(p)})
    return sorted(out, key=lambda c: c["name"], reverse=True)


def prune(path=None):
    path = path or folder()
    for c in list_copies(path)[keep():]:
        try:
            os.remove(os.path.join(path, c["name"]))
            log.info("old off-site backup removed: %s", c["name"])
        except OSError as e:
            log.warning("couldn't remove old off-site backup %s: %s", c["name"], e)


def _status(ok, text):
    db.set_setting("offsite_last_at", str(time.time()))
    db.set_setting("offsite_last_ok", "1" if ok else "0")
    db.set_setting("offsite_last_msg", text[:300])


def send(src=None):
    """Encrypt a backup (src, else a fresh copy of the database) into the off-site folder and prune old copies.
    Returns (ok, message). Never raises."""
    try:
        path = folder()
        k = _key()
        if k is None:
            raise ValueError("No passphrase is set for off-site backups.")
        err = check_folder(path)
        if err:
            raise ValueError(err)
        made = None
        if not src:
            import sqlite3
            fd, made = tempfile.mkstemp(suffix=".db", prefix="fmp-offsite-")
            os.close(fd)
            dst_db = sqlite3.connect(made)
            db.conn().backup(dst_db)
            dst_db.close()
            src = made
        try:
            name = f"fleet-offsite-{time.strftime('%Y%m%d-%H%M%S')}.fmpbak"
            encrypt_file(src, os.path.join(path, name), *k)
        finally:
            if made:
                try:
                    os.remove(made)
                except OSError:
                    pass
        prune(path)
        size = os.path.getsize(os.path.join(path, name))
        log.info("off-site backup written: %s (%s bytes)", name, f"{size:,}")
        _status(True, f"Saved {name}")
        return True, f"Encrypted copy saved: {name}"
    except Exception as e:                       # a missing drive or a full disk must not stop the program
        msg = str(e) if isinstance(e, ValueError) else f"The copy couldn't be written ({type(e).__name__}: {e})."
        log.warning("off-site backup failed: %s", msg)
        try:
            _status(False, msg)
        except Exception:  # nosec B110  # a status update must never break the backup
            pass
        return False, msg


def after_backup(path):
    """Called after each automatic backup."""
    if enabled():
        ok, msg = send(path)
        if not ok:
            for r in db.q("SELECT id FROM users WHERE role='owner' AND status='active'"):
                db.notify(r["id"], f"Off-site backup failed: {msg}", "/system#offsite", "warning")


def status():
    t = db.setting("offsite_last_at", "")
    return {"on": enabled(), "folder": folder(), "keep": keep(), "has_key": has_key(), "key_set_at": key_set_at(),
            "last_at": float(t) if t else None, "last_ok": db.setting("offsite_last_ok", "1") == "1",
            "last_msg": db.setting("offsite_last_msg", ""), "copies": list_copies() if folder() else []}


def main(argv):
    """python -m fmpro.offsite <backup.fmpbak> <out.db>: decrypt a copy (asks for the passphrase)."""
    import getpass
    if len(argv) != 2:
        print("Usage: python -m fmpro.offsite <backup.fmpbak> <out.db>")
        return 2
    if os.path.exists(argv[1]):
        print(f"{argv[1]} already exists; pick a new file name.")
        return 2
    try:
        decrypt_file(argv[0], argv[1], getpass.getpass("Passphrase: "))
    except BadFile as e:
        if os.path.exists(argv[1]):
            os.remove(argv[1])
        print(e)
        return 1
    print(f"Decrypted to {argv[1]}. Close Fleet Manager Pro and copy it over data\\fleet.db to restore it.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
