"""Isolated optional yt-dlp audio downloader with non-root runtime updates."""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.parse
from typing import Any

from app import config

logger = logging.getLogger(__name__)


def validate_url(url: str) -> str:
    cleaned = (url or "").strip()
    if not cleaned:
        raise ValueError("الرابط فارغ")
    parsed = urllib.parse.urlparse(cleaned)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        raise ValueError("يُسمح فقط بروابط http أو https")
    return cleaned


def _ytdlp_env() -> dict[str, str]:
    env = dict(os.environ)
    existing = env.get("PYTHONPATH", "")
    parts = [config.PY_PACKAGES_DIR]
    if existing:
        parts.append(existing)
    env["PYTHONPATH"] = os.pathsep.join(parts)
    cache_dir = os.path.join(config.CONFIG_DIR, "cache")
    try:
        os.makedirs(cache_dir, exist_ok=True)
    except OSError:
        pass
    env["HOME"] = config.CONFIG_DIR
    env["XDG_CACHE_HOME"] = cache_dir
    return env


def _detect_js_runtime() -> tuple[str, str]:
    """Return (runtime_name, executable_path) preferring deno over node."""
    deno = shutil.which("deno")
    if deno:
        return "deno", deno
    node = shutil.which("node")
    if node:
        return "node", node
    return "", ""


def build_ytdlp_command(
    url: str,
    output_dir: str,
    cookies_file: str | None = None,
    audio_quality: str = "0",
) -> list[str]:
    valid_url = validate_url(url)
    out_tmpl = os.path.join(output_dir, "%(title).150s.%(ext)s")
    cmd = [
        sys.executable,
        "-m",
        "yt_dlp",
        "--no-playlist",
        "--no-warnings",
        "--remote-components",
        "ejs:github",
        "-f",
        "bestaudio/best",
        "--extract-audio",
        "--audio-format",
        "mp3",
        "--audio-quality",
        str(audio_quality or "0"),
        "--add-metadata",
        "--print-json",
        "-o",
        out_tmpl,
    ]
    rt_name, _ = _detect_js_runtime()
    if rt_name:
        cmd += ["--js-runtimes", rt_name]
    if cookies_file and os.path.isfile(cookies_file) and os.path.getsize(cookies_file) > 0:
        cmd += ["--cookies", cookies_file]
    cmd.append(valid_url)
    return cmd


def get_ytdlp_version() -> str:
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "yt_dlp", "--version"],
            capture_output=True,
            text=True,
            timeout=15,
            env=_ytdlp_env(),
        )
        if proc.returncode == 0:
            return proc.stdout.strip()
        return ""
    except Exception:
        return ""


def get_ytdlp_status(cookies_file: str | None = None) -> dict[str, Any]:
    cf = cookies_file or config.get_settings().get("ytdlp_cookies_file", "")
    version = get_ytdlp_version()
    cookies_present = bool(cf and os.path.isfile(cf) and os.path.getsize(cf) > 0)
    cookies_size = os.path.getsize(cf) if cookies_present else 0
    _, js_path = _detect_js_runtime()
    return {
        "installed": bool(version),
        "version": version or "غير مثبّت",
        "cookies_file": cf,
        "cookies_present": cookies_present,
        "cookies_size": cookies_size,
        "js_runtime": js_path,
        "packages_dir": config.PY_PACKAGES_DIR,
    }


def update_ytdlp(config_dir: str | None = None) -> dict[str, Any]:
    target_dir = os.path.join(config_dir or config.CONFIG_DIR, "py_packages")
    os.makedirs(target_dir, exist_ok=True)
    before = get_ytdlp_version()
    cmd = [
        sys.executable,
        "-m",
        "pip",
        "install",
        "--no-cache-dir",
        "--upgrade",
        "--target",
        target_dir,
        "yt-dlp[default]",
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=180,
            env=_ytdlp_env(),
        )
    except Exception as e:
        return {
            "ok": False,
            "before": before,
            "after": before,
            "output": str(e),
        }

    # Ensure current process sees updated package path
    if target_dir not in sys.path:
        sys.path.insert(0, target_dir)
    after = get_ytdlp_version()
    output = (proc.stdout + "\n" + proc.stderr).strip()[-1500:]
    return {
        "ok": proc.returncode == 0,
        "before": before,
        "after": after,
        "output": output,
    }


def _extract_best_thumbnail(info: dict[str, Any]) -> str:
    thumbs = info.get("thumbnails") or []
    best_url = ""
    best_score = -1
    for t in thumbs:
        if not isinstance(t, dict):
            continue
        url = str(t.get("url") or "").strip()
        if not url.startswith(("http://", "https://")):
            continue
        low = url.lower()
        if "storyboard" in low or ".vtt" in low:
            continue
        w = int(t.get("width") or 0)
        h = int(t.get("height") or 0)
        area = w * h
        bonus = 0
        if "maxresdefault" in low:
            bonus = 2_000_000
        elif "sddefault" in low:
            bonus = 1_000_000
        elif "hqdefault" in low:
            bonus = 500_000
        score = area + bonus
        if score > best_score:
            best_score = score
            best_url = url
    if best_url:
        return best_url
    fallback = str(info.get("thumbnail") or "").strip()
    return fallback if fallback.startswith(("http://", "https://")) else ""


def download_audio(
    url: str,
    staging_dir: str | None = None,
    cookies_file: str | None = None,
    audio_quality: str | None = None,
    timeout: int = 300,
) -> dict[str, Any]:
    """Download audio from a URL into staging_dir as MP3 and return metadata + path."""
    settings = config.get_settings()
    base_staging = staging_dir or config.STAGING_DIR
    os.makedirs(base_staging, exist_ok=True)
    cf = cookies_file if cookies_file is not None else settings.get("ytdlp_cookies_file", "")
    aq = str(audio_quality if audio_quality is not None else settings.get("ytdlp_audio_quality", "0"))

    with tempfile.TemporaryDirectory(prefix="dl_", dir=base_staging) as tmpdir:
        # Copy cookies.txt so yt-dlp never overwrites or strips session cookies from the original file
        effective_cookies: str | None = None
        if cf and os.path.isfile(cf) and os.path.getsize(cf) > 0:
            tmp_cookies = os.path.join(tmpdir, "cookies.txt")
            shutil.copy2(cf, tmp_cookies)
            effective_cookies = tmp_cookies
        cmd = build_ytdlp_command(url, tmpdir, cookies_file=effective_cookies, audio_quality=aq)
        logger.info("Downloading URL with yt-dlp: %s", url)
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout,
                env=_ytdlp_env(),
            )
        except subprocess.TimeoutExpired:
            raise RuntimeError("انتهت مهلة التنزيل (تجاوزت 5 دقائق)")

        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "").strip()
            raise RuntimeError(f"فشل التنزيل عبر yt-dlp: {err[-500:]}")

        # Parse JSON info from last JSON line
        info: dict[str, Any] = {}
        for line in reversed(proc.stdout.splitlines()):
            line = line.strip()
            if line.startswith("{") and line.endswith("}"):
                try:
                    info = json.loads(line)
                    break
                except Exception:
                    continue

        mp3_files = sorted(
            os.path.join(tmpdir, f)
            for f in os.listdir(tmpdir)
            if f.lower().endswith(".mp3") and os.path.isfile(os.path.join(tmpdir, f))
        )
        if not mp3_files:
            raise RuntimeError("لم يتم إنتاج ملف MP3 بعد التنزيل")

        src_mp3 = mp3_files[0]
        final_name = os.path.basename(src_mp3)
        dst_mp3 = os.path.join(base_staging, final_name)
        if os.path.exists(dst_mp3):
            stem, ext = os.path.splitext(final_name)
            n = 2
            while os.path.exists(os.path.join(base_staging, f"{stem} ({n}){ext}")):
                n += 1
            dst_mp3 = os.path.join(base_staging, f"{stem} ({n}){ext}")
        shutil.move(src_mp3, dst_mp3)

        return {
            "file_path": dst_mp3,
            "original_name": os.path.basename(dst_mp3),
            "title": str(info.get("title") or "").strip(),
            "uploader": str(info.get("uploader") or info.get("channel") or "").strip(),
            "artist": str(info.get("artist") or "").strip(),
            "track": str(info.get("track") or "").strip(),
            "duration": float(info.get("duration") or 0.0),
            "thumbnail_url": _extract_best_thumbnail(info),
        }
