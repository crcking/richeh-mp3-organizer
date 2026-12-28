"""Configuration management: environment defaults + persisted JSON overrides."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any

# Base directories (read directly from env; not overridden via Web UI for safety)
CONFIG_DIR = os.path.abspath(os.environ.get("CONFIG_DIR", "/config"))
DATA_DIR = os.path.abspath(os.environ.get("DATA_DIR", "/data"))
WATCH_ROOT = os.path.abspath(os.environ.get("WATCH_ROOT", "/watch"))

PY_PACKAGES_DIR = os.path.join(CONFIG_DIR, "py_packages")
SETTINGS_PATH = os.path.join(CONFIG_DIR, "settings.json")
DB_PATH = os.path.join(CONFIG_DIR, "state.db")

DEFAULT_INBOX_DIR = os.path.abspath(os.environ.get("DEFAULT_INBOX_DIR", os.path.join(DATA_DIR, "inbox")))
DEFAULT_DONE_DIR = os.path.abspath(os.environ.get("DEFAULT_DONE_DIR", os.path.join(DATA_DIR, "done")))
DEFAULT_REVIEW_DIR = os.path.abspath(os.environ.get("DEFAULT_REVIEW_DIR", os.path.join(DATA_DIR, "review")))
DEFAULT_DUPLICATES_DIR = os.path.abspath(os.environ.get("DEFAULT_DUPLICATES_DIR", os.path.join(DATA_DIR, "duplicates")))
PROCESSING_DIR = os.path.abspath(os.environ.get("PROCESSING_DIR", os.path.join(DATA_DIR, "processing")))
STAGING_DIR = os.path.abspath(os.environ.get("STAGING_DIR", os.path.join(DATA_DIR, "processing", "_staging")))

WEB_PORT = int(os.environ.get("WEB_PORT", "8787"))
LOG_LEVEL = os.environ.get("LOG_LEVEL", "INFO").upper()

# Prepend runtime-upgraded packages directory so yt-dlp updates work as non-root UID 999
if PY_PACKAGES_DIR not in sys.path:
    sys.path.insert(0, PY_PACKAGES_DIR)

# Ensure scripts/ is importable regardless of cwd
_APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SCRIPTS_DIR = os.path.join(_APP_ROOT, "scripts")
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)


def _parse_bool(val: str | bool | None, default: bool = False) -> bool:
    if isinstance(val, bool):
        return val
    if val is None:
        return default
    return str(val).strip().lower() in ("1", "true", "yes", "on")


def _parse_int(val: Any, default: int) -> int:
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def _env_defaults() -> dict[str, Any]:
    gemini_key = os.environ.get("GEMINI_API_KEY", "").strip()
    gemini_enabled_env = os.environ.get("GEMINI_ENABLED")
    plex_token = os.environ.get("PLEX_TOKEN", "").strip()
    plex_section_id = os.environ.get("PLEX_SECTION_ID", "").strip()
    plex_enabled_env = os.environ.get("PLEX_ENABLED")
    return {
        "default_lang": os.environ.get("DEFAULT_LANG", "smart-ar").strip() or "smart-ar",
        "filename_format": os.environ.get("FILENAME_FORMAT", "{artist} - {title}").strip() or "{artist} - {title}",
        "save_covers": _parse_bool(os.environ.get("SAVE_COVERS"), True),
        "fetch_album_poster": _parse_bool(os.environ.get("FETCH_ALBUM_POSTER"), True),
        "auto_video_thumbnail": _parse_bool(os.environ.get("AUTO_VIDEO_THUMBNAIL"), True),
        "duplicate_detection": _parse_bool(os.environ.get("DUPLICATE_DETECTION"), True),
        "cover_format": os.environ.get("COVER_FORMAT", "jpg").strip().lower() or "jpg",
        "min_res": _parse_int(os.environ.get("MIN_RES"), 500),
        "update_album": _parse_bool(os.environ.get("UPDATE_ALBUM"), False),
        "watch_poll_interval": max(2, _parse_int(os.environ.get("WATCH_POLL_INTERVAL"), 5)),
        "file_stability_seconds": max(2, _parse_int(os.environ.get("FILE_STABILITY_SECONDS"), 8)),
        "gemini_api_key": gemini_key,
        "gemini_model": os.environ.get("GEMINI_MODEL", "gemini-flash-latest").strip() or "gemini-flash-latest",
        "gemini_enabled": _parse_bool(gemini_enabled_env, bool(gemini_key)),
        "telegram_bot_token": os.environ.get("TELEGRAM_BOT_TOKEN", "").strip(),
        "telegram_allowed_users": os.environ.get("TELEGRAM_ALLOWED_USERS", "").strip(),
        "telegram_notify_chat_id": os.environ.get("TELEGRAM_NOTIFY_CHAT_ID", "").strip(),
        "ytdlp_cookies_file": os.environ.get("YTDLP_COOKIES_FILE", os.path.join(CONFIG_DIR, "cookies.txt")).strip(),
        "ytdlp_audio_quality": str(os.environ.get("YTDLP_AUDIO_QUALITY", "0")).strip() or "0",
        "plex_url": os.environ.get("PLEX_URL", "").strip(),
        "plex_token": plex_token,
        "plex_section_id": plex_section_id,
        "plex_scan_path": os.environ.get("PLEX_SCAN_PATH", "").strip(),
        "plex_enabled": _parse_bool(plex_enabled_env, bool(plex_token and plex_section_id)),
    }


def get_extra_watch_dirs() -> list[str]:
    raw = os.environ.get("EXTRA_WATCH_DIRS", "").strip()
    if not raw:
        return []
    out = []
    for part in raw.split(","):
        p = part.strip()
        if p:
            out.append(os.path.abspath(p))
    return out


SECRET_KEYS = {"gemini_api_key", "telegram_bot_token", "plex_token"}
ALLOWED_EDITABLE_KEYS = {
    "default_lang",
    "filename_format",
    "save_covers",
    "fetch_album_poster",
    "auto_video_thumbnail",
    "duplicate_detection",
    "cover_format",
    "min_res",
    "update_album",
    "watch_poll_interval",
    "file_stability_seconds",
    "gemini_api_key",
    "gemini_model",
    "gemini_enabled",
    "telegram_bot_token",
    "telegram_allowed_users",
    "telegram_notify_chat_id",
    "ytdlp_cookies_file",
    "ytdlp_audio_quality",
    "plex_url",
    "plex_token",
    "plex_section_id",
    "plex_scan_path",
    "plex_enabled",
}
VALID_LANGS = {"smart-ar", "ar", "en", "auto", "keep"}

_lock = threading.RLock()


def ensure_dirs() -> None:
    for d in (
        CONFIG_DIR,
        PY_PACKAGES_DIR,
        DATA_DIR,
        DEFAULT_INBOX_DIR,
        DEFAULT_DONE_DIR,
        DEFAULT_REVIEW_DIR,
        DEFAULT_DUPLICATES_DIR,
        PROCESSING_DIR,
        STAGING_DIR,
    ):
        os.makedirs(d, exist_ok=True)
    # WATCH_ROOT may not be writable or may be created by mount; ignore errors gracefully
    try:
        os.makedirs(WATCH_ROOT, exist_ok=True)
    except OSError:
        pass


def _read_overrides() -> dict[str, Any]:
    if not os.path.isfile(SETTINGS_PATH):
        return {}
    try:
        with open(SETTINGS_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_overrides(data: dict[str, Any]) -> None:
    os.makedirs(CONFIG_DIR, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".settings_", suffix=".json", dir=CONFIG_DIR)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, SETTINGS_PATH)
    except Exception:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        raise


def _mask_secret(value: str) -> str:
    if not value:
        return ""
    if len(value) <= 8:
        return "••••••••"
    return f"{value[:4]}••••{value[-4:]}"


def get_settings(masked: bool = False) -> dict[str, Any]:
    with _lock:
        merged = _env_defaults()
        overrides = _read_overrides()
        for k, v in overrides.items():
            if k in ALLOWED_EDITABLE_KEYS:
                merged[k] = v

        # Clamp / normalize
        if merged["default_lang"] not in VALID_LANGS:
            merged["default_lang"] = "smart-ar"
        if merged["cover_format"] not in ("jpg", "png"):
            merged["cover_format"] = "jpg"
        merged["min_res"] = max(200, min(2000, _parse_int(merged["min_res"], 500)))
        merged["watch_poll_interval"] = max(2, min(120, _parse_int(merged["watch_poll_interval"], 5)))
        merged["file_stability_seconds"] = max(2, min(120, _parse_int(merged["file_stability_seconds"], 8)))

        if masked:
            out = dict(merged)
            out["gemini_api_key_set"] = bool(merged["gemini_api_key"])
            out["telegram_bot_token_set"] = bool(merged["telegram_bot_token"])
            out["plex_token_set"] = bool(merged["plex_token"])
            out["gemini_api_key"] = _mask_secret(merged["gemini_api_key"])
            out["telegram_bot_token"] = _mask_secret(merged["telegram_bot_token"])
            out["plex_token"] = _mask_secret(merged["plex_token"])
            out["paths"] = {
                "config_dir": CONFIG_DIR,
                "data_dir": DATA_DIR,
                "watch_root": WATCH_ROOT,
                "inbox_dir": DEFAULT_INBOX_DIR,
                "done_dir": DEFAULT_DONE_DIR,
                "review_dir": DEFAULT_REVIEW_DIR,
                "duplicates_dir": DEFAULT_DUPLICATES_DIR,
                "processing_dir": PROCESSING_DIR,
            }
            return out
        return merged


def update_settings(patch: dict[str, Any]) -> dict[str, Any]:
    with _lock:
        overrides = _read_overrides()
        for k, v in patch.items():
            if k not in ALLOWED_EDITABLE_KEYS:
                continue
            if k in SECRET_KEYS:
                # Ignore masked echo back from UI; empty string clears only if explicitly cleared via clear_* flag
                if isinstance(v, str) and "••••" in v:
                    continue
                if v is None:
                    continue
                overrides[k] = str(v).strip()
            elif k in ("save_covers", "fetch_album_poster", "auto_video_thumbnail", "duplicate_detection", "update_album", "gemini_enabled", "plex_enabled"):
                overrides[k] = _parse_bool(v, False)
            elif k in ("min_res", "watch_poll_interval", "file_stability_seconds"):
                overrides[k] = _parse_int(v, overrides.get(k, 5))
            elif k == "default_lang":
                val = str(v).strip()
                if val in VALID_LANGS:
                    overrides[k] = val
            elif k == "cover_format":
                val = str(v).strip().lower()
                if val in ("jpg", "png"):
                    overrides[k] = val
            else:
                overrides[k] = str(v).strip()

        if patch.get("clear_gemini_api_key"):
            overrides["gemini_api_key"] = ""
            overrides["gemini_enabled"] = False
        if patch.get("clear_telegram_bot_token"):
            overrides["telegram_bot_token"] = ""
        if patch.get("clear_plex_token"):
            overrides["plex_token"] = ""
            overrides["plex_enabled"] = False

        _write_overrides(overrides)
        return get_settings(masked=True)


def get_allowed_fs_roots() -> list[str]:
    roots = [os.path.realpath(DATA_DIR)]
    watch_real = os.path.realpath(WATCH_ROOT)
    if watch_real not in roots:
        roots.append(watch_real)
    # Include extra watch dirs if outside WATCH_ROOT/DATA_DIR
    for p in get_extra_watch_dirs():
        rp = os.path.realpath(p)
        if not any(rp == r or rp.startswith(r + os.sep) for r in roots):
            roots.append(rp)
    return roots


def is_path_within_roots(path: str, roots: list[str] | None = None) -> bool:
    check_roots = roots if roots is not None else get_allowed_fs_roots()
    rp = os.path.realpath(path)
    for root in check_roots:
        r = os.path.realpath(root)
        if rp == r or rp.startswith(r + os.sep):
            return True
    return False


def parse_allowed_telegram_ids(raw: str) -> set[int]:
    ids: set[int] = set()
    for part in (raw or "").replace(";", ",").split(","):
        p = part.strip()
        if not p:
            continue
        try:
            ids.add(int(p))
        except ValueError:
            continue
    return ids


def ensure_cookies_parent(cookies_file: str) -> None:
    if cookies_file:
        Path(cookies_file).parent.mkdir(parents=True, exist_ok=True)
