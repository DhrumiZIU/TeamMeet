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


@lru_cache(maxsize=1)
def get_config() -> Dict[str, Any]:
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def reload_config() -> Dict[str, Any]:
    get_config.cache_clear()
    return get_config()


def save_config(cfg: Dict[str, Any]) -> None:
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)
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
