"""
scripts/backup.py
Create (or verify/restore) Fernet-encrypted local backups of the SQLite DB and config/ folder.
Backups NEVER leave the local machine.
Usage:
  VM_ENCRYPTION_KEY=... python scripts/backup.py
  VM_ENCRYPTION_KEY=... python scripts/backup.py --verify data/backups/backup_....zip.enc
  VM_ENCRYPTION_KEY=... python scripts/backup.py --list
  VM_ENCRYPTION_KEY=... python scripts/backup.py --restore-staging voicemanager_backup_YYYYmmdd_HHMMSS.zip.enc

Restore NEVER overwrites the live database: it extracts into data/restore_staging/<timestamp>/,
checks integrity and writes RESTORE_INSTRUCTIONS.txt describing the manual swap (server stopped).
"""
import argparse
import hashlib
import io
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import zipfile
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))


def create_backup(out_dir: str = "data/backups", db_path: str | None = None) -> str:
    """Encrypt data/voicemanager.db (or `db_path`, snapshotted consistently) + config/ into out_dir."""
    from app.config.settings import BASE_DIR
    from app.core.security.crypto import encrypt_bytes

    os.makedirs(os.path.join(BASE_DIR, out_dir), exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    out_path = os.path.join(BASE_DIR, out_dir, f"voicemanager_backup_{ts}.zip.enc")
    n = 1
    while os.path.exists(out_path):  # never overwrite an existing backup created in the same second
        out_path = os.path.join(BASE_DIR, out_dir, f"voicemanager_backup_{ts}_{n}.zip.enc")
        n += 1

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        db_file = os.path.join(BASE_DIR, "data", "voicemanager.db")
        if db_path:
            if os.path.exists(db_path):
                zf.writestr("data/voicemanager.db", _sqlite_snapshot_bytes(db_path))
        elif os.path.exists(db_file):
            zf.write(db_file, arcname="data/voicemanager.db")
        cfg_dir = os.path.join(BASE_DIR, "config")
        for root, _, files in os.walk(cfg_dir):
            for fname in files:
                full = os.path.join(root, fname)
                rel = os.path.relpath(full, BASE_DIR)
                zf.write(full, arcname=rel)

    encrypted = encrypt_bytes(buf.getvalue())
    with open(out_path, "wb") as f:
        f.write(encrypted)
    try:
        os.chmod(out_path, 0o600)
    except OSError:
        pass
    print(f"Encrypted local backup written -> {out_path} ({len(encrypted)} bytes)")
    return out_path


def verify_backup(enc_path: str) -> list[str]:
    from app.core.security.crypto import decrypt_bytes

    with open(enc_path, "rb") as f:
        plain_zip = decrypt_bytes(f.read())
    with zipfile.ZipFile(io.BytesIO(plain_zip), "r") as zf:
        names = zf.namelist()
    print(f"Backup verified OK ({len(names)} archived files): {names}")
    return names


# ── v2 (Phase 5) additive helpers used by the Security Center (/admin/ops/backups) ──

BACKUP_NAME_RE = re.compile(r"^voicemanager_backup_\d{8}_\d{6}(?:_\d{1,4})?\.zip\.enc$")
STAGING_ROOT = "data/restore_staging"
_ALLOWED_TOP = ("data/", "config/")


def _base_dir() -> str:
    from app.config.settings import BASE_DIR
    return BASE_DIR


def _sqlite_ro_uri(path: str) -> str:
    """RFC-8089 read-only SQLite URI safe for Windows drive paths and POSIX paths."""
    from pathlib import Path
    return f"{Path(path).resolve().as_uri()}?mode=ro"


def _sqlite_snapshot_bytes(src: str) -> bytes:
    """Consistent copy of a (possibly live, WAL-mode) SQLite file via the online backup API."""
    fd, tmp = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    try:
        s = sqlite3.connect(_sqlite_ro_uri(src), uri=True)
        d = sqlite3.connect(tmp)
        try:
            s.backup(d)
        finally:
            d.close()
            s.close()
        with open(tmp, "rb") as f:
            return f.read()
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


def _sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def backup_sha256(path: str) -> str:
    side = path + ".sha256"
    try:
        if os.path.exists(side) and os.path.getmtime(side) >= os.path.getmtime(path):
            with open(side, "r", encoding="utf-8") as f:
                v = f.read().strip()
            if re.fullmatch(r"[0-9a-f]{64}", v):
                return v
    except OSError:
        pass
    v = _sha256_file(path)
    try:
        with open(side, "w", encoding="utf-8") as f:
            f.write(v)
    except OSError:
        pass
    return v


def resolve_backup(name: str, out_dir: str = "data/backups") -> str:
    """Map a backup file NAME (never a path) to its absolute path; raises ValueError/FileNotFoundError."""
    if not BACKUP_NAME_RE.match(name or ""):
        raise ValueError("invalid backup name")
    root = os.path.realpath(os.path.join(_base_dir(), out_dir))
    p = os.path.realpath(os.path.join(root, name))
    if os.path.dirname(p) != root:
        raise ValueError("invalid backup name")
    if not os.path.isfile(p):
        raise FileNotFoundError(name)
    return p


def list_backups(out_dir: str = "data/backups") -> list[dict]:
    """Newest first: name, size_bytes, created_at (UTC ISO), sha256 of the encrypted file."""
    root = os.path.join(_base_dir(), out_dir)
    if not os.path.isdir(root):
        return []
    out = []
    for name in os.listdir(root):
        if not BACKUP_NAME_RE.match(name):
            continue
        p = os.path.join(root, name)
        st = os.stat(p)
        out.append({"name": name, "size_bytes": st.st_size,
                    "created_at": datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat(),
                    "sha256": backup_sha256(p)})
    out.sort(key=lambda b: (b["created_at"], b["name"]), reverse=True)
    return out


def _sqlite_integrity(path: str) -> str:
    conn = sqlite3.connect(_sqlite_ro_uri(path), uri=True)
    try:
        return str(conn.execute("PRAGMA integrity_check").fetchone()[0])
    finally:
        conn.close()


def _safe_members(zf: zipfile.ZipFile) -> list[zipfile.ZipInfo]:
    good = []
    for m in zf.infolist():
        n = m.filename.replace("\\", "/")
        if m.is_dir():
            continue
        if n.startswith("/") or ".." in n.split("/") or not n.startswith(_ALLOWED_TOP):
            raise ValueError(f"unsafe archive member: {n!r}")
        good.append(m)
    return good


def verify_backup_detailed(enc_path: str) -> dict:
    """Decrypt + CRC-check the archive + SQLite PRAGMA integrity_check of the contained DB."""
    from app.core.security.crypto import decrypt_bytes

    with open(enc_path, "rb") as f:
        raw = f.read()
    result = {"name": os.path.basename(enc_path), "sha256": hashlib.sha256(raw).hexdigest(), "size_bytes": len(raw),
              "decrypt_ok": False, "zip_ok": False, "files": [], "db_present": False, "db_integrity": None, "ok": False}
    try:
        plain = decrypt_bytes(raw)
    except Exception as e:  # wrong key / tampered → InvalidToken
        result["error"] = f"decryption failed ({type(e).__name__})"
        return result
    result["decrypt_ok"] = True
    with zipfile.ZipFile(io.BytesIO(plain), "r") as zf:
        bad = zf.testzip()
        result["zip_ok"] = bad is None
        result["files"] = zf.namelist()
        try:
            _safe_members(zf)
        except ValueError as e:
            result["error"] = str(e)
            return result
        if "data/voicemanager.db" in result["files"]:
            result["db_present"] = True
            fd, tmp = tempfile.mkstemp(suffix=".db")
            os.close(fd)
            try:
                with open(tmp, "wb") as f:
                    f.write(zf.read("data/voicemanager.db"))
                result["db_integrity"] = _sqlite_integrity(tmp)
            except sqlite3.DatabaseError as e:
                result["db_integrity"] = f"error: {e}"
            finally:
                os.remove(tmp)
    result["ok"] = bool(result["zip_ok"] and (not result["db_present"] or result["db_integrity"] == "ok"))
    return result


RESTORE_INSTRUCTIONS = """TaskMeet — staged restore of {name}
Created: {created} (UTC)   Backup SHA-256: {sha}
Integrity: archive CRC {zip_status}; SQLite PRAGMA integrity_check = {db_integrity}

The LIVE database was NOT modified. To complete the restore manually:

  1. Stop the TaskMeet server (Ctrl+C in its terminal, or stop the service).
  2. Keep a copy of the current state first:
       cp data/voicemanager.db data/voicemanager.db.before_restore_{stamp}
       cp -R config config.before_restore_{stamp}
  3. Swap in the staged files:
       cp "{staging}/data/voicemanager.db" data/voicemanager.db
       cp -R "{staging}/config/." config/          (only if you also want the old settings)
  4. Remove stale SQLite side files if present:  rm -f data/voicemanager.db-wal data/voicemanager.db-shm
  5. chmod 600 data/voicemanager.db  and start the server again.
  6. Sign in as admin → Security Center → Audit log → "Verify chain now".

The encryption key (VM_ENCRYPTION_KEY) must be the one that was active when the backup was made.
Delete this staging folder when you are done: it contains an unencrypted copy of the database.
"""


def restore_to_staging(enc_path: str, staging_root: str = STAGING_ROOT) -> dict:
    """Decrypt + verify, then extract into <staging_root>/<UTC timestamp>/ (never touches the live DB)."""
    from app.core.security.crypto import decrypt_bytes

    check = verify_backup_detailed(enc_path)
    if not check["ok"]:
        raise ValueError(check.get("error") or "backup failed the integrity check")
    with open(enc_path, "rb") as f:
        plain = decrypt_bytes(f.read())
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    root = os.path.realpath(os.path.join(_base_dir(), staging_root))
    os.makedirs(root, mode=0o700, exist_ok=True)
    dest = os.path.join(root, stamp)
    n = 1
    while os.path.exists(dest):
        dest = os.path.join(root, f"{stamp}_{n}")
        n += 1
    os.makedirs(dest, mode=0o700)
    written = []
    try:
        with zipfile.ZipFile(io.BytesIO(plain), "r") as zf:
            for m in _safe_members(zf):
                target = os.path.realpath(os.path.join(dest, m.filename))
                if not target.startswith(dest + os.sep):
                    raise ValueError(f"unsafe archive member: {m.filename!r}")
                os.makedirs(os.path.dirname(target), exist_ok=True)
                with zf.open(m) as src, open(target, "wb") as out:
                    shutil.copyfileobj(src, out)
                try:
                    os.chmod(target, 0o600)
                except OSError:
                    pass
                written.append(m.filename)
        db_integrity = None
        staged_db = os.path.join(dest, "data", "voicemanager.db")
        if os.path.exists(staged_db):
            db_integrity = _sqlite_integrity(staged_db)
            if db_integrity != "ok":
                raise ValueError(f"staged database failed integrity_check: {db_integrity}")
    except Exception:
        shutil.rmtree(dest, ignore_errors=True)
        raise
    rel = os.path.relpath(dest, _base_dir())
    text = RESTORE_INSTRUCTIONS.format(name=os.path.basename(enc_path), created=stamp, sha=check["sha256"],
                                       zip_status="ok" if check["zip_ok"] else "FAILED",
                                       db_integrity=db_integrity or "n/a (no database in archive)",
                                       stamp=stamp, staging=rel)
    with open(os.path.join(dest, "RESTORE_INSTRUCTIONS.txt"), "w", encoding="utf-8") as f:
        f.write(text)
    return {"staging_dir": rel, "files": written, "db_integrity": db_integrity, "backup_sha256": check["sha256"],
            "instructions": text}


def list_staged_restores(staging_root: str = STAGING_ROOT) -> list[dict]:
    root = os.path.join(_base_dir(), staging_root)
    if not os.path.isdir(root):
        return []
    out = []
    for name in sorted(os.listdir(root), reverse=True):
        p = os.path.join(root, name)
        if os.path.isdir(p) and re.fullmatch(r"\d{8}_\d{6}(?:_\d+)?", name):
            out.append({"name": name, "path": os.path.relpath(p, _base_dir()),
                        "has_instructions": os.path.exists(os.path.join(p, "RESTORE_INSTRUCTIONS.txt")),
                        "created_at": datetime.fromtimestamp(os.stat(p).st_mtime, tz=timezone.utc).isoformat()})
    return out


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--verify", default=None, help="Verify an encrypted .zip.enc backup file")
    p.add_argument("--list", action="store_true", help="List backups in data/backups")
    p.add_argument("--restore-staging", default=None, help="Extract a backup NAME into data/restore_staging/<ts>/")
    args = p.parse_args()
    if args.list:
        for b in list_backups():
            print(f"{b['created_at']}  {b['size_bytes']:>12}  {b['sha256'][:16]}…  {b['name']}")
    elif args.restore_staging:
        res = restore_to_staging(resolve_backup(os.path.basename(args.restore_staging)))
        print(res["instructions"])
    elif args.verify:
        verify_backup(args.verify)
    else:
        create_backup()
