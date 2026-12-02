"""
app/core/security/uploads.py
Hardened file uploads (SECURITY item 10).

  • type allowlist by extension AND magic bytes (never trust Content-Type)
  • size limits (streamed; aborts as soon as the limit is crossed)
  • random server-side names; files stored OUTSIDE the web root (data/uploads/…)
  • served back only with Content-Disposition: attachment + nosniff + sandbox CSP
  • audio duration limits via the existing ffmpeg decoder (argument lists, no shell)
"""
from __future__ import annotations

import hashlib
import os
import re
import secrets
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Optional

from fastapi import HTTPException, UploadFile
from fastapi.responses import FileResponse

from app.config.settings import BASE_DIR, get_config

UPLOAD_ROOT = Path(BASE_DIR) / "data" / "uploads"

# kind -> (extensions, magic predicates)
_MAGIC = {
    "pdf": lambda b: b.startswith(b"%PDF-"),
    "png": lambda b: b.startswith(b"\x89PNG\r\n\x1a\n"),
    "jpg": lambda b: b[:3] == b"\xff\xd8\xff",
    "gif": lambda b: b[:6] in (b"GIF87a", b"GIF89a"),
    "webp": lambda b: b[:4] == b"RIFF" and b[8:12] == b"WEBP",
    "wav": lambda b: b[:4] == b"RIFF" and b[8:12] == b"WAVE",
    "webm": lambda b: b[:4] == b"\x1a\x45\xdf\xa3",
    "ogg": lambda b: b[:4] == b"OggS",
    "mp3": lambda b: b[:3] == b"ID3" or (len(b) > 1 and b[0] == 0xFF and (b[1] & 0xE0) == 0xE0),
    "m4a": lambda b: b[4:8] == b"ftyp",
    "zip": lambda b: b[:4] == b"PK\x03\x04",           # docx/xlsx/pptx are zip containers
    "txt": lambda b: _looks_text(b),
    "csv": lambda b: _looks_text(b),
    "md": lambda b: _looks_text(b),
    "json": lambda b: _looks_text(b) and b.lstrip()[:1] in (b"{", b"["),
}
EXT_KIND = {
    ".pdf": "pdf", ".png": "png", ".jpg": "jpg", ".jpeg": "jpg", ".gif": "gif", ".webp": "webp",
    ".wav": "wav", ".webm": "webm", ".ogg": "ogg", ".mp3": "mp3", ".m4a": "m4a",
    ".docx": "zip", ".xlsx": "zip", ".pptx": "zip", ".zip": "zip",
    ".txt": "txt", ".csv": "csv", ".md": "md", ".log": "txt", ".json": "json",
}
ATTACHMENT_EXTS = (".pdf", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".docx", ".xlsx", ".pptx", ".txt", ".csv", ".md",
                   ".log", ".json", ".zip")
AUDIO_EXTS = (".wav", ".webm", ".ogg", ".mp3", ".m4a")
_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._ -]+")


def _looks_text(b: bytes) -> bool:
    if b"\x00" in b[:4096]:
        return False
    try:
        b[:4096].decode("utf-8")
        return True
    except UnicodeDecodeError:
        return False


@dataclass
class StoredFile:
    stored_name: str       # random, server-side
    original_name: str     # sanitised, display only
    path: Path
    size: int
    sha256: str
    kind: str


def sanitize_display_name(name: str) -> str:
    base = os.path.basename(name or "file")
    base = _SAFE_NAME_RE.sub("_", base).strip(" .") or "file"
    return base[:120]


def sniff_ok(head: bytes, ext: str) -> bool:
    kind = EXT_KIND.get(ext.lower())
    return bool(kind) and _MAGIC[kind](head)


async def save_upload(upload: UploadFile, subdir: str, allowed_exts: Iterable[str] = ATTACHMENT_EXTS,
                      max_bytes: Optional[int] = None) -> StoredFile:
    """Validate and store an upload outside the web root. Raises 413/415/422 on violations."""
    max_bytes = max_bytes or int(get_config().get("uploads", {}).get("attachment_max_mb", 10)) * 1024 * 1024
    original = sanitize_display_name(upload.filename or "file")
    ext = os.path.splitext(original)[1].lower()
    if ext not in tuple(allowed_exts):
        raise HTTPException(status_code=415, detail=f"File type {ext or '(none)'} is not allowed.")
    safe_sub = re.sub(r"[^a-z0-9_-]", "", subdir.lower()) or "misc"
    folder = UPLOAD_ROOT / safe_sub
    folder.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(folder, 0o700)
    except OSError:
        pass
    stored_name = secrets.token_hex(16) + ext
    dest = folder / stored_name
    h = hashlib.sha256()
    size = 0
    head = b""
    try:
        with open(dest, "wb") as out:
            while True:
                chunk = await upload.read(64 * 1024)
                if not chunk:
                    break
                if len(head) < 4096:
                    head += chunk[: 4096 - len(head)]
                size += len(chunk)
                if size > max_bytes:
                    raise HTTPException(status_code=413, detail=f"File exceeds the {max_bytes // (1024 * 1024)} MB limit.")
                h.update(chunk)
                out.write(chunk)
        try:
            os.chmod(dest, 0o600)
        except OSError:
            pass
        if size == 0:
            raise HTTPException(status_code=422, detail="Empty file.")
        if not sniff_ok(head, ext):
            raise HTTPException(status_code=415, detail="File content does not match its extension.")
    except HTTPException:
        dest.unlink(missing_ok=True)
        raise
    return StoredFile(stored_name=stored_name, original_name=original, path=dest, size=size, sha256=h.hexdigest(),
                      kind=EXT_KIND[ext])


def resolve_stored(subdir: str, stored_name: str) -> Path:
    """Map a stored name back to a path, refusing traversal."""
    safe_sub = re.sub(r"[^a-z0-9_-]", "", subdir.lower()) or "misc"
    if not re.fullmatch(r"[0-9a-f]{32}\.[a-z0-9]{1,5}", stored_name or ""):
        raise HTTPException(status_code=404, detail="Not found")
    p = (UPLOAD_ROOT / safe_sub / stored_name).resolve()
    if p.parent != (UPLOAD_ROOT / safe_sub).resolve() or not p.is_file():
        raise HTTPException(status_code=404, detail="Not found")
    return p


def attachment_response(path: Path, download_name: str, media_type: str = "application/octet-stream") -> FileResponse:
    """Always download (never render inline) + defensive headers."""
    resp = FileResponse(path, media_type=media_type, filename=sanitize_display_name(download_name))
    resp.headers["Content-Disposition"] = f'attachment; filename="{sanitize_display_name(download_name)}"'
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Content-Security-Policy"] = "default-src 'none'; sandbox"
    return resp


def check_audio_bytes(data: bytes, ext: str = ".wav", max_mb: Optional[int] = None) -> None:
    """Fast pre-checks for in-memory audio uploads (biometrics never persist raw audio)."""
    max_mb = max_mb or int(get_config().get("app", {}).get("upload_size_limit_mb", 50))
    if len(data) > max_mb * 1024 * 1024:
        raise HTTPException(status_code=413, detail=f"Audio exceeds the {max_mb} MB limit.")
    if ext and ext.lower() in AUDIO_EXTS and not sniff_ok(data[:4096], ext.lower()):
        raise HTTPException(status_code=415, detail="Audio content does not match its declared type.")
