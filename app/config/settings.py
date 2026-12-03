"""
app/config/settings.py
Central configuration loader so thresholds, device profiles, and localized
UI strings are never hardcoded or duplicated across modules.
"""
import json
import os
from functools import lru_cache
from typing import Any, Dict, Optional

BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
CONFIG_PATH = os.path.join(BASE_DIR, "config", "config.json")


def resolve_path(rel_or_abs: str) -> str:
    """Resolve a path relative to the project root if it is not already absolute."""
    if os.path.isabs(rel_or_abs):
        return rel_or_abs
    return os.path.join(BASE_DIR, rel_or_abs)


def _csv_env(name: str) -> list[str]:
    """Parse a comma-separated env var into a clean list (trailing / stripped)."""
    raw = os.environ.get(name, "") or ""
    return [part.strip().rstrip("/") for part in raw.split(",") if part.strip()]


def _apply_env_overrides(cfg: Dict[str, Any]) -> None:
    """
    Overlay deployment-specific values from the environment onto config.json.

    Needed because the frontend and backend live on different origins once the
    frontend is hosted on Vercel: the browser's Origin header is the Vercel
    domain, which config.json cannot know at build time.

      VM_CORS_ORIGINS   https://taskmeet.vercel.app,https://www.example.com
      VM_ALLOWED_HOSTS  taskmeet-api.onrender.com

    cors_origins is read by BOTH the CORS middleware in app/main.py and the
    WebSocket origin check in app/api/live.py (_ws_origin_allowed), so setting
    VM_CORS_ORIGINS authorises the Vercel frontend for REST and /live at once.
    """
    extra_origins = _csv_env("VM_CORS_ORIGINS")
    if extra_origins:
        app_cfg = cfg.setdefault("app", {})
        current = list(app_cfg.get("cors_origins", []))
        # Append rather than replace so local development origins keep working.
        for origin in extra_origins:
            if origin not in current:
                current.append(origin)
        app_cfg["cors_origins"] = current

    # Access-token lifetime. A deployment without a shared database cannot
    # serve /auth/refresh (the refresh row lives on whichever instance handled
    # the login), so a short-lived access token would log the user out as soon
    # as the first refresh is attempted. Raising the lifetime keeps a stateless
    # deployment usable; it is capped to a day so a typo cannot mint a token
    # that effectively never expires.
    raw_minutes = (os.environ.get("VM_ACCESS_TOKEN_MINUTES") or "").strip()
    if raw_minutes:
        try:
            minutes = int(raw_minutes)
        except ValueError:
            minutes = 0
        if 1 <= minutes <= 1440:
            cfg.setdefault("auth", {})["access_token_expire_minutes"] = minutes

    extra_hosts = _csv_env("VM_ALLOWED_HOSTS")
    if extra_hosts:
        net_cfg = cfg.setdefault("network", {})
        current_hosts = list(net_cfg.get(
            "allowed_hosts",
            ["127.0.0.1", "localhost", "::1", "[::1]", "test", "testserver"],
        ))
        for host in extra_hosts:
            if host not in current_hosts:
                current_hosts.append(host)
        net_cfg["allowed_hosts"] = current_hosts


@lru_cache(maxsize=1)
def get_config() -> Dict[str, Any]:
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    _apply_env_overrides(cfg)
    return cfg


def reload_config() -> Dict[str, Any]:
    get_config.cache_clear()
    return get_config()


def save_config(cfg: Dict[str, Any]) -> None:
    # get_config() overlays VM_CORS_ORIGINS / VM_ALLOWED_HOSTS onto the dict it
    # returns. Admin endpoints mutate that same dict and save it, so strip the
    # env-derived entries first: otherwise they are written into config.json
    # permanently and would survive removing the env var.
    import copy

    to_write = copy.deepcopy(cfg)

    env_origins = set(_csv_env("VM_CORS_ORIGINS"))
    if env_origins and isinstance(to_write.get("app"), dict):
        origins = to_write["app"].get("cors_origins")
        if isinstance(origins, list):
            to_write["app"]["cors_origins"] = [
                o for o in origins if str(o).rstrip("/") not in env_origins
            ]

    env_hosts = set(_csv_env("VM_ALLOWED_HOSTS"))
    if env_hosts and isinstance(to_write.get("network"), dict):
        hosts = to_write["network"].get("allowed_hosts")
        if isinstance(hosts, list):
            to_write["network"]["allowed_hosts"] = [
                h for h in hosts if str(h).rstrip("/") not in env_hosts
            ]

    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(to_write, f, indent=2)
    reload_config()


def get_device_profiles() -> Dict[str, Any]:
    cfg = get_config()
    path = resolve_path(cfg.get("device_profiles_file", "config/device_profiles.json"))
    if not os.path.exists(path):
        return {"default": {"similarity_threshold": cfg["matching"]["similarity_threshold"], "quality_min": cfg["enrollment"]["quality_threshold"], "sample_rate": 16000}, "profiles": {}}
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def save_device_profiles(data: Dict[str, Any]) -> None:
    cfg = get_config()
    path = resolve_path(cfg.get("device_profiles_file", "config/device_profiles.json"))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)


def get_device_threshold(device_key: Optional[str] = None) -> Dict[str, Any]:
    """Return effective threshold & quality minimum for a device profile key."""
    cfg = get_config()
    dp = get_device_profiles()
    default_cfg = dp.get("default", {})
    base = {
        "similarity_threshold": float(default_cfg.get("similarity_threshold", cfg["matching"]["similarity_threshold"])),
        "quality_min": float(default_cfg.get("quality_min", cfg["enrollment"]["quality_threshold"])),
        "sample_rate": int(default_cfg.get("sample_rate", 16000)),
        "profile_matched": "default",
    }
    if device_key and device_key in dp.get("profiles", {}):
        prof = dp["profiles"][device_key]
        base.update({
            "similarity_threshold": float(prof.get("similarity_threshold", base["similarity_threshold"])),
            "quality_min": float(prof.get("quality_min", base["quality_min"])),
            "sample_rate": int(prof.get("sample_rate", base["sample_rate"])),
            "profile_matched": device_key,
        })
    return base


def get_strings(lang: str = "en") -> Dict[str, str]:
    cfg = get_config()
    strings_dir = resolve_path(cfg.get("strings_dir", "config/strings"))
    safe_lang = lang if lang in ("en", "hi", "gu") else cfg.get("default_language", "en")
    en_path = os.path.join(strings_dir, "en.json")
    lang_path = os.path.join(strings_dir, f"{safe_lang}.json")
    result: Dict[str, str] = {}
    if os.path.exists(en_path):
        with open(en_path, "r", encoding="utf-8") as f:
            result.update(json.load(f))
    if safe_lang != "en" and os.path.exists(lang_path):
        with open(lang_path, "r", encoding="utf-8") as f:
            result.update(json.load(f))
    return result
