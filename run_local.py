#!/usr/bin/env python3
"""
run_local.py — Cross-platform launcher for TaskMeet (Windows, macOS, Linux).
Ensures UTF-8 stdio/env, creates .env keys if missing, sets Windows-safe
HuggingFace copy behavior (no Admin symlink privileges required), and starts Uvicorn.
"""
from __future__ import annotations

import os
import secrets
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def _ensure_utf8_console() -> None:
    for stream_name in ("stdout", "stderr"):
        stream = getattr(sys, stream_name, None)
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _pick_python() -> str:
    if os.name == "nt":
        candidates = [ROOT / "venv" / "Scripts" / "python.exe", ROOT / ".venv" / "Scripts" / "python.exe"]
    else:
        candidates = [ROOT / "venv" / "bin" / "python", ROOT / ".venv" / "bin" / "python"]
    for cand in candidates:
        if cand.is_file():
            return str(cand)
    return sys.executable


def _ensure_env_file() -> dict[str, str]:
    env_path = ROOT / ".env"
    if not env_path.exists():
        print("Generating local .env keys (stored on this machine only)...")
        secret = secrets.token_urlsafe(48)
        from cryptography.fernet import Fernet
        enc_key = Fernet.generate_key().decode("utf-8")
        content = (
            f"VM_SECRET_KEY={secret}\n"
            f"VM_ENCRYPTION_KEY={enc_key}\n"
            "VM_ADMIN_USERNAME=admin\n"
            "VM_ADMIN_PASSWORD=Admin@1234!\n"
            "VM_ADMIN_EMAIL=admin@company.com\n"
        )
        env_path.write_text(content, encoding="utf-8")
        try:
            os.chmod(env_path, 0o600)
        except OSError:
            pass
    parsed: dict[str, str] = {}
    for line in env_path.read_text(encoding="utf-8").splitlines():
        raw = line.strip()
        if not raw or raw.startswith("#") or "=" not in raw:
            continue
        k, v = raw.split("=", 1)
        parsed[k.strip()] = v.strip().strip('"').strip("'")
    return parsed


def main() -> int:
    _ensure_utf8_console()
    os.chdir(ROOT)
    py_exe = _pick_python()
    if Path(py_exe).resolve() != Path(sys.executable).resolve() and not os.environ.get("TM_REEXEC"):
        env = os.environ.copy()
        env["TM_REEXEC"] = "1"
        env.setdefault("PYTHONUTF8", "1")
        if os.name == "nt":
            env.setdefault("HF_HUB_DISABLE_SYMLINKS", "1")
            env.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
        return subprocess.call([py_exe, str(Path(__file__).resolve()), *sys.argv[1:]], env=env)

    env = os.environ.copy()
    env.setdefault("PYTHONUTF8", "1")
    if os.name == "nt":
        env.setdefault("HF_HUB_DISABLE_SYMLINKS", "1")
        env.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
    for k, v in _ensure_env_file().items():
        env.setdefault(k, v)

    host = env.get("TM_HOST", "127.0.0.1")
    port = env.get("TM_PORT", "8000")
    print(f"Starting TaskMeet at http://{host}:{port} ...")
    return subprocess.call(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", host, "--port", str(port)],
        env=env,
    )


if __name__ == "__main__":
    raise SystemExit(main())
