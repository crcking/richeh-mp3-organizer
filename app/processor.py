"""Serialized MP3 processing pipeline wrapping scripts/mp3_organizer.py."""

from __future__ import annotations

import argparse
import json
import logging
import os
import queue
import re
import shutil
import threading
import traceback
import urllib.parse
from typing import Any, Callable

import mp3_organizer

from app import ai_resolver, config, downloader
from app.db import Database, compute_file_fingerprint

logger = logging.getLogger(__name__)

_YT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")


def extract_youtube_video_id(url: str) -> str:
    """Extract an 11-char YouTube video ID from common URL formats."""
    raw = (url or "").strip()
    if not raw.startswith(("http://", "https://")):
        return ""
    parsed = urllib.parse.urlparse(raw)
    host = parsed.netloc.lower()
    vid = ""
    if "youtu.be" in host:
        vid = parsed.path.strip("/").split("/")[0]
    elif "youtube.com" in host or "youtube-nocookie.com" in host:
        if parsed.path.startswith("/shorts/") or parsed.path.startswith("/embed/"):
            parts = [p for p in parsed.path.split("/") if p]
            if len(parts) >= 2:
                vid = parts[1]
        else:
            qs = urllib.parse.parse_qs(parsed.query)
            vid = (qs.get("v") or [""])[0]
    return vid if (vid and _YT_ID_RE.match(vid)) else ""


def derive_youtube_thumbnail(url: str) -> str:
    """Extract a YouTube video ID from common URL formats and return its hqdefault thumbnail URL."""
    vid = extract_youtube_video_id(url)
    return f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg" if vid else ""


def _read_audio_stats(mp3_path: str) -> dict[str, Any]:
    size = 0
    duration = 0.0
    bitrate_kbps = 0
    artist = ""
    title = ""
    try:
        size = os.path.getsize(mp3_path)
    except OSError:
        pass
    try:
        data = mp3_organizer.ffprobe_json(mp3_path)
        fmt = data.get("format") or {}
        duration = float(fmt.get("duration") or 0.0)
        br = int(fmt.get("bit_rate") or 0)
        bitrate_kbps = br // 1000 if br else 0
        tags = {k.lower(): str(v).strip() for k, v in (fmt.get("tags") or {}).items()}
        artist = tags.get("artist", "")
        title = tags.get("title", "")
    except Exception:
        pass
    return {
        "size": size,
        "duration": round(duration, 2),
        "bitrate": bitrate_kbps,
        "artist": artist,
        "title": title,
    }


def _find_existing_duplicate(
    output_dir: str,
    candidate_mp3: str,
    artist: str,
    title: str,
) -> tuple[str, str] | None:
    """Search output_dir for an already-existing track matching filename or artist+title+duration."""
    if not os.path.isdir(output_dir):
        return None
    cand_stem = os.path.splitext(mp3_organizer.nfc(os.path.basename(candidate_mp3)))[0]
    norm_cand_stem = mp3_organizer.normalize_text(cand_stem)
    cand_real = os.path.realpath(candidate_mp3)
    cand_dur = _read_audio_stats(candidate_mp3)["duration"]

    for entry in os.listdir(output_dir):
        if not entry.lower().endswith(".mp3"):
            continue
        ex_path = os.path.join(output_dir, entry)
        if not os.path.isfile(ex_path):
            continue
        if os.path.realpath(ex_path) == cand_real:
            continue
        ex_stem = os.path.splitext(mp3_organizer.nfc(entry))[0]
        norm_ex_stem = mp3_organizer.normalize_text(ex_stem)
        if norm_cand_stem and norm_cand_stem == norm_ex_stem:
            return ex_path, "نفس اسم الأغنية والفنان"

        # Fast pre-filter before running ffprobe on existing files
        if artist and title:
            stem_sim = mp3_organizer.similarity(cand_stem, ex_stem)
            if stem_sim >= 0.55:
                ex_stats = _read_audio_stats(ex_path)
                ex_a = ex_stats["artist"]
                ex_t = ex_stats["title"]
                if not ex_a and " - " in ex_stem:
                    ex_a, ex_t = [p.strip() for p in ex_stem.split(" - ", 1)]
                if (
                    ex_a
                    and ex_t
                    and mp3_organizer.artist_similarity(artist, ex_a) >= 0.90
                    and mp3_organizer.similarity(title, ex_t) >= 0.90
                ):
                    dur_ok = True
                    if cand_dur > 5 and ex_stats["duration"] > 5:
                        dur_ok = abs(cand_dur - ex_stats["duration"]) <= 15.0
                    if dur_ok:
                        return ex_path, "نفس الفنان والأغنية والمدة"
    return None


def safe_move(src: str, dst: str) -> str:
    """Move file or directory safely across mount points/filesystems."""
    dst_parent = os.path.dirname(os.path.abspath(dst))
    os.makedirs(dst_parent, exist_ok=True)
    if os.path.exists(dst):
        if os.path.isdir(dst) and not os.path.islink(dst):
            shutil.rmtree(dst)
        else:
            os.remove(dst)
    try:
        os.replace(src, dst)
        return dst
    except OSError:
        return shutil.move(src, dst)


def unique_path(dest_dir: str, name: str) -> str:
    """Return a non-colliding path inside dest_dir."""
    os.makedirs(dest_dir, exist_ok=True)
    name = mp3_organizer.nfc(name)
    candidate = os.path.join(dest_dir, name)
    if not os.path.exists(candidate):
        return candidate
    if os.path.splitext(name)[1]:
        stem, ext = os.path.splitext(name)
    else:
        stem, ext = name, ""
    n = 2
    while True:
        alt = os.path.join(dest_dir, f"{stem} ({n}){ext}")
        if not os.path.exists(alt):
            return alt
        n += 1


def _make_org_args(
    target: str,
    *,
    lang: str,
    save_covers: bool,
    fetch_album_poster: bool,
    cover_format: str,
    min_res: int,
    filename_format: str,
    update_album: bool,
    allow_low_confidence: bool = False,
    album_cover_url: str | None = None,
    covers_dir: str | None = None,
) -> argparse.Namespace:
    return argparse.Namespace(
        target=target,
        plan=None,
        apply=None,
        verify=False,
        lang=lang,
        format=filename_format,
        no_rename=False,
        no_tags=False,
        update_album=update_album,
        no_embed=False,
        no_save_covers=not save_covers,
        covers_dir=covers_dir,
        no_album_cover=not fetch_album_poster,
        album_cover_url=album_cover_url,
        cover_format=cover_format,
        allow_low_confidence=allow_low_confidence,
        min_res=min_res,
    )


def _list_mp3_files(target: str) -> list[str]:
    if os.path.isfile(target):
        return [target] if target.lower().endswith(".mp3") else []
    if os.path.isdir(target):
        return sorted(
            os.path.join(target, f)
            for f in os.listdir(target)
            if f.lower().endswith(".mp3") and os.path.isfile(os.path.join(target, f))
        )
    return []


NotifyCallback = Callable[[dict[str, Any], dict[str, Any] | None], None]


class ProcessorService:
    def __init__(self, db: Database) -> None:
        self.db = db
        self._queue: queue.Queue[dict[str, Any] | None] = queue.Queue()
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._inflight_paths: set[str] = set()
        self._inflight_lock = threading.Lock()
        self._notify_callbacks: list[NotifyCallback] = []
        self._process_lock = threading.Lock()

    def add_notify_callback(self, cb: NotifyCallback) -> None:
        self._notify_callbacks.append(cb)

    def _emit_notify(self, job: dict[str, Any], review: dict[str, Any] | None = None) -> None:
        for cb in list(self._notify_callbacks):
            try:
                cb(job, review)
            except Exception as e:
                logger.warning("Notify callback failed: %s", e)

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._worker_loop, name="mp3-processor", daemon=True)
        self._thread.start()
        logger.info("ProcessorService started")

    def stop(self) -> None:
        self._stop_event.set()
        self._queue.put(None)
        if self._thread:
            self._thread.join(timeout=10)
        logger.info("ProcessorService stopped")

    def is_path_inflight(self, path: str) -> bool:
        rp = os.path.realpath(path)
        with self._inflight_lock:
            return rp in self._inflight_paths

    def enqueue_path(
        self,
        source_path: str,
        *,
        watch_folder: dict[str, Any] | None = None,
        origin: str = "watch",
        lang: str | None = None,
        mode: str | None = None,
        output_dir: str | None = None,
        review_dir: str | None = None,
        save_covers: bool | None = None,
        telegram_chat_id: str = "",
    ) -> dict[str, Any] | None:
        source_path = os.path.abspath(source_path)
        if not os.path.exists(source_path):
            return None
        rp = os.path.realpath(source_path)
        with self._inflight_lock:
            if rp in self._inflight_paths:
                return None
            self._inflight_paths.add(rp)

        settings = config.get_settings()
        is_dir = os.path.isdir(source_path)
        wf_id = watch_folder["id"] if watch_folder else None
        eff_mode = mode or (watch_folder["mode"] if watch_folder else "move")
        eff_output = output_dir or (watch_folder["output_dir"] if watch_folder else config.DEFAULT_DONE_DIR)
        eff_review = review_dir or (watch_folder["review_dir"] if watch_folder else config.DEFAULT_REVIEW_DIR)
        eff_lang = lang or (watch_folder["lang"] if watch_folder else settings["default_lang"])
        eff_save_covers = (
            save_covers
            if save_covers is not None
            else (bool(watch_folder["save_covers"]) if watch_folder else bool(settings["save_covers"]))
        )

        job = self.db.create_job(
            source_path=source_path,
            original_name=mp3_organizer.nfc(os.path.basename(source_path)),
            watch_folder_id=wf_id,
            origin=origin,
            item_type="album" if is_dir else "file",
            status="pending",
            telegram_chat_id=telegram_chat_id,
        )
        self._queue.put(
            {
                "kind": "process_path",
                "job_id": job["id"],
                "source_path": source_path,
                "real_path": rp,
                "mode": eff_mode,
                "output_dir": eff_output,
                "review_dir": eff_review,
                "lang": eff_lang,
                "save_covers": eff_save_covers,
                "telegram_chat_id": telegram_chat_id,
            }
        )
        return job

    def enqueue_url_download(
        self,
        url: str,
        *,
        origin: str = "web_url",
        lang: str | None = None,
        telegram_chat_id: str = "",
    ) -> dict[str, Any]:
        valid_url = downloader.validate_url(url)
        settings = config.get_settings()
        eff_lang = lang if lang in config.VALID_LANGS else settings["default_lang"]
        job = self.db.create_job(
            source_path=valid_url,
            original_name=valid_url,
            origin=origin,
            item_type="file",
            status="pending",
            telegram_chat_id=telegram_chat_id,
        )
        self._queue.put(
            {
                "kind": "download_url",
                "job_id": job["id"],
                "url": valid_url,
                "lang": eff_lang,
                "save_covers": bool(settings["save_covers"]),
                "output_dir": config.DEFAULT_DONE_DIR,
                "review_dir": config.DEFAULT_REVIEW_DIR,
                "telegram_chat_id": telegram_chat_id,
            }
        )
        return job

    def _worker_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                task = self._queue.get(timeout=1.0)
            except queue.Empty:
                continue
            if task is None:
                break
            try:
                if task["kind"] == "download_url":
                    self._handle_download_url(task)
                else:
                    self._handle_process_path(task)
            except Exception as e:
                logger.exception("Unhandled worker error for task %s: %s", task, e)
                job_id = task.get("job_id")
                if job_id:
                    updated = self.db.update_job(job_id, status="failed", error_message=str(e)[:500])
                    if updated:
                        self._emit_notify(updated, None)
            finally:
                rp = task.get("real_path")
                if rp:
                    with self._inflight_lock:
                        self._inflight_paths.discard(rp)
                self._queue.task_done()

    def _handle_download_url(self, task: dict[str, Any]) -> None:
        job_id = task["job_id"]
        settings = config.get_settings(masked=False)
        if settings.get("duplicate_detection", True) and not task.get("force"):
            vid = extract_youtube_video_id(task["url"])
            existing = self.db.find_completed_job_by_url_or_vid(task["url"], vid)
            if existing:
                updated = self.db.update_job(
                    job_id,
                    status="duplicate",
                    final_name=existing.get("final_name", ""),
                    final_path=existing.get("final_path", ""),
                    artist=existing.get("artist", ""),
                    title=existing.get("title", ""),
                    album=existing.get("album", ""),
                    cover_url=existing.get("cover_url", ""),
                    error_message=f"رابط مكرر — موجودة مسبقاً: {existing.get('final_name', '')}",
                )
                if updated:
                    self._emit_notify(updated, None)
                return

        self.db.update_job(job_id, status="processing")
        try:
            dl_info = downloader.download_audio(task["url"], staging_dir=config.STAGING_DIR)
        except Exception as e:
            updated = self.db.update_job(job_id, status="failed", error_message=str(e)[:500])
            if updated:
                self._emit_notify(updated, None)
            return

        file_path = dl_info["file_path"]
        thumb_url = dl_info.get("thumbnail_url") or derive_youtube_thumbnail(task["url"])
        self.db.update_job(
            job_id,
            source_path=file_path,
            artist=dl_info.get("artist") or "",
            title=dl_info.get("track") or dl_info.get("title") or "",
        )
        subtask = {
            "kind": "process_path",
            "job_id": job_id,
            "source_path": file_path,
            "real_path": os.path.realpath(file_path),
            "mode": "move",
            "output_dir": task["output_dir"],
            "review_dir": task["review_dir"],
            "lang": task["lang"],
            "save_covers": task["save_covers"],
            "telegram_chat_id": task.get("telegram_chat_id", ""),
            "thumbnail_url": thumb_url,
        }
        self._handle_process_path(subtask)

    def _apply_ai_enrichment(self, manifest: dict[str, Any], target: str, lang: str, settings: dict[str, Any]) -> None:
        api_key = (settings.get("gemini_api_key") or "").strip()
        if not api_key or not settings.get("gemini_enabled"):
            return
        model = settings.get("gemini_model") or "gemini-2.5-flash"
        base_dir = target if os.path.isdir(target) else os.path.dirname(target)

        for entry in manifest.get("tracks", []):
            needs_ai = entry.get("confidence") in ("LOW", "UNMATCHED")
            # Also enrich Arabic tracks whose matched metadata is still Latin in smart-ar / ar mode
            if (
                not needs_ai
                and lang in ("smart-ar", "ar")
                and entry.get("is_arabic")
                and not (mp3_organizer.has_arabic(entry.get("artist", "")) and mp3_organizer.has_arabic(entry.get("title", "")))
            ):
                needs_ai = True
            if not needs_ai:
                continue

            src_path = os.path.join(base_dir, entry["source_file"])
            if not os.path.isfile(src_path):
                continue
            try:
                info = mp3_organizer.read_mp3_info(src_path)
            except Exception:
                continue

            ai_res = ai_resolver.resolve_track_metadata(
                raw_filename=entry["source_file"],
                info=info,
                current_entry=entry,
                lang=lang,
                api_key=api_key,
                model=model,
            )
            if not ai_res:
                continue

            logger.info(
                "Gemini resolved '%s' -> artist='%s', title='%s', is_arabic=%s",
                entry["source_file"],
                ai_res["artist"],
                ai_res["title"],
                ai_res["is_arabic"],
            )
            entry["is_arabic"] = ai_res["is_arabic"]
            search_lang = "smart-ar" if lang == "smart-ar" else ("ar" if ai_res["is_arabic"] and lang == "ar" else lang)
            rematch = mp3_organizer.find_best_match(
                ai_res["artist"],
                ai_res["title"],
                info["duration"],
                search_lang,
            )
            if rematch and rematch["score"] >= mp3_organizer.CONFIDENCE_THRESHOLD:
                entry["confidence"] = "HIGH"
                entry["score"] = rematch["score"]
                entry["source"] = f"ai+{rematch['source']}"
                entry["cover_url"] = rematch["cover_url"]
                entry["matched_album"] = rematch["album"]
                if not entry.get("album") or settings.get("update_album"):
                    entry["album"] = rematch["album"]
                if lang == "smart-ar":
                    if ai_res["is_arabic"]:
                        entry["artist"] = ai_res["artist"] if mp3_organizer.has_arabic(ai_res["artist"]) else rematch["artist"]
                        entry["title"] = ai_res["title"] if mp3_organizer.has_arabic(ai_res["title"]) else rematch["title"]
                    else:
                        entry["artist"] = rematch["artist"] or ai_res["artist"]
                        entry["title"] = rematch["title"] or ai_res["title"]
                elif lang == "ar":
                    entry["artist"] = ai_res["artist"] if mp3_organizer.has_arabic(ai_res["artist"]) else rematch["artist"]
                    entry["title"] = ai_res["title"] if mp3_organizer.has_arabic(ai_res["title"]) else rematch["title"]
                elif lang == "keep":
                    pass
                else:
                    entry["artist"] = rematch["artist"] or ai_res["artist"]
                    entry["title"] = rematch["title"] or ai_res["title"]
            else:
                # Keep Gemini's clean suggested name so user sees it inside Review screen
                if ai_res["artist"]:
                    entry["artist"] = ai_res["artist"]
                if ai_res["title"]:
                    entry["title"] = ai_res["title"]
                entry["source"] = "ai_suggestion"

        # Refresh album poster detection if directory
        if manifest.get("is_dir"):
            manifest["album_poster"] = mp3_organizer.detect_album_poster(
                True, manifest.get("tracks", []), None
            )

    def _isolate_as_duplicate(
        self,
        *,
        job_id: int,
        processed_mp3: str,
        src_covers_dir: str,
        existing_path: str,
        output_dir: str,
        artist: str,
        title: str,
        album: str,
        cover_url: str,
        score: float,
        reason: str,
    ) -> dict[str, Any]:
        final_name = mp3_organizer.nfc(os.path.basename(processed_mp3))
        dup_box = unique_path(config.DEFAULT_DUPLICATES_DIR, f"job_{job_id}")
        os.makedirs(dup_box, exist_ok=True)
        dup_path = os.path.join(dup_box, final_name)
        safe_move(processed_mp3, dup_path)

        dup_cover_path = ""
        if src_covers_dir and os.path.isdir(src_covers_dir):
            for cf in os.listdir(src_covers_dir):
                if cf.lower().endswith((".jpg", ".jpeg", ".png")):
                    ext = os.path.splitext(cf)[1]
                    dst_cov = os.path.join(dup_box, f"cover{ext}")
                    safe_move(os.path.join(src_covers_dir, cf), dst_cov)
                    dup_cover_path = dst_cov
                    break

        dup_stats = _read_audio_stats(dup_path)
        ex_stats = _read_audio_stats(existing_path)
        ex_job = self.db.find_done_job_by_final_path(existing_path)

        self.db.create_duplicate_item(
            job_id=job_id,
            duplicate_path=dup_path,
            duplicate_cover_path=dup_cover_path,
            existing_path=existing_path,
            existing_job_id=ex_job["id"] if ex_job else None,
            output_dir=output_dir,
            artist=artist,
            title=title,
            reason=reason,
            dup_duration=dup_stats["duration"],
            dup_size=dup_stats["size"],
            dup_bitrate=dup_stats["bitrate"],
            existing_duration=ex_stats["duration"],
            existing_size=ex_stats["size"],
            existing_bitrate=ex_stats["bitrate"],
        )

        updated = self.db.update_job(
            job_id,
            status="duplicate",
            final_name=final_name,
            final_path=dup_path,
            artist=artist,
            title=title,
            album=album,
            cover_url=cover_url,
            score=score,
            error_message=f"مكرر ({reason}) — نُقل إلى مجلد المكرر",
        )
        if updated:
            self._emit_notify(updated, None)
        return updated or {}

    def _handle_process_path(self, task: dict[str, Any]) -> None:
        with self._process_lock:
            job_id = task["job_id"]
            src_path = task["source_path"]
            mode = task["mode"]
            output_dir = task["output_dir"]
            review_dir = task["review_dir"]
            lang = task["lang"]
            save_covers = bool(task["save_covers"])
            settings = config.get_settings()

            if not os.path.exists(src_path):
                updated = self.db.update_job(job_id, status="skipped", error_message="الملف لم يعد موجوداً")
                if updated:
                    self._emit_notify(updated, None)
                return

            # In-place deduplication check
            if mode == "in_place" and os.path.isfile(src_path):
                try:
                    fp = compute_file_fingerprint(src_path)
                    if self.db.is_fingerprint_processed(fp):
                        self.db.update_job(job_id, status="skipped", error_message="تمت معالجته مسبقاً")
                        return
                except Exception:
                    pass

            self.db.update_job(job_id, status="processing")
            is_dir = os.path.isdir(src_path)
            os.makedirs(output_dir, exist_ok=True)
            os.makedirs(review_dir, exist_ok=True)

            work_dir = None
            target = src_path
            try:
                if mode == "move":
                    work_dir = os.path.join(config.PROCESSING_DIR, f"job_{job_id}")
                    os.makedirs(work_dir, exist_ok=True)
                    target = os.path.join(work_dir, mp3_organizer.nfc(os.path.basename(src_path)))
                    safe_move(src_path, target)

                org_args = _make_org_args(
                    target,
                    lang=lang,
                    save_covers=save_covers,
                    fetch_album_poster=bool(settings["fetch_album_poster"]),
                    cover_format=settings["cover_format"],
                    min_res=int(settings["min_res"]),
                    filename_format=settings["filename_format"],
                    update_album=bool(settings["update_album"]),
                )

                manifest = mp3_organizer.build_manifest(target, org_args)
                video_thumb = (task.get("thumbnail_url") or "").strip()
                if video_thumb:
                    for tr in manifest.get("tracks", []):
                        tr["video_thumbnail_url"] = video_thumb

                self._apply_ai_enrichment(manifest, target, lang, settings)

                # Optional automatic video thumbnail fallback when a clean name is known
                # but no official Deezer/Apple Music cover was matched.
                used_video_thumb = False
                if settings.get("auto_video_thumbnail", True):
                    for tr in manifest.get("tracks", []):
                        v_thumb = (tr.get("video_thumbnail_url") or "").strip()
                        if not tr.get("cover_url") and v_thumb:
                            has_clean_name = bool(tr.get("artist") and tr.get("title")) and (
                                tr.get("source") == "ai_suggestion" or tr.get("confidence") == "HIGH"
                            )
                            if has_clean_name:
                                tr["cover_url"] = v_thumb
                                tr["crop"] = "square"
                                tr["confidence"] = "HIGH"
                                tr["source"] = "video_thumbnail"
                                used_video_thumb = True
                if used_video_thumb:
                    org_args.min_res = min(300, int(settings["min_res"]))

                tracks = manifest.get("tracks", [])
                if not tracks:
                    raise RuntimeError("لم يتم العثور على ملفات MP3 صالحة")

                high_tracks = [t for t in tracks if t.get("confidence") == "HIGH" and t.get("cover_url")]
                low_tracks = [t for t in tracks if t not in high_tracks]
                first = tracks[0]

                # Decision: all HIGH -> apply & finish; otherwise -> send to review
                if not low_tracks:
                    apply_errors: list[str] = []
                    rc = mp3_organizer.apply_manifest(manifest, org_args, error_out=apply_errors)
                    if rc != 0:
                        raise RuntimeError(apply_errors[0] if apply_errors else "فشل تطبيق الوسوم أو دمج الغلاف عبر ffmpeg")

                    verify_min_res = org_args.min_res
                    if is_dir:
                        vrc = mp3_organizer.verify_target(target, verify_min_res, None)
                        if vrc != 0:
                            raise RuntimeError("فشل التحقق التلقائي من ملفات الألبوم")
                        if mode == "move":
                            final_dir = unique_path(output_dir, os.path.basename(target))
                            safe_move(target, final_dir)
                            final_path = final_dir
                        else:
                            final_path = target
                            for mp3_f in _list_mp3_files(target):
                                self.db.mark_file_processed(mp3_f, job_id=job_id)

                        album_name = (manifest.get("album_poster") or {}).get("album") or first.get("album") or ""
                        cover_url = (manifest.get("album_poster") or {}).get("url") or first.get("cover_url") or ""
                        updated = self.db.update_job(
                            job_id,
                            status="done",
                            final_name=os.path.basename(final_path),
                            final_path=final_path,
                            artist=first.get("artist", ""),
                            title=f"{len(tracks)} أغنية",
                            album=album_name,
                            cover_url=cover_url,
                            confidence="HIGH",
                            score=round(sum(float(t.get("score", 0)) for t in tracks) / len(tracks), 3),
                        )
                        if updated:
                            self._emit_notify(updated, None)
                    else:
                        # Single file
                        out_files = _list_mp3_files(os.path.dirname(target))
                        if mode == "move":
                            if not out_files:
                                raise RuntimeError("لم يتم العثور على ملف MP3 الناتج بعد المعالجة")
                            processed_mp3 = out_files[0]
                            vrc = mp3_organizer.verify_target(processed_mp3, verify_min_res, None)
                            if vrc != 0:
                                raise RuntimeError("فشل التحقق التلقائي من الملف الناتج")

                            if settings.get("duplicate_detection", True):
                                dup_hit = _find_existing_duplicate(
                                    output_dir,
                                    processed_mp3,
                                    first.get("artist", ""),
                                    first.get("title", ""),
                                )
                                if dup_hit:
                                    ex_path, reason = dup_hit
                                    self._isolate_as_duplicate(
                                        job_id=job_id,
                                        processed_mp3=processed_mp3,
                                        src_covers_dir=os.path.join(os.path.dirname(processed_mp3), "covers"),
                                        existing_path=ex_path,
                                        output_dir=output_dir,
                                        artist=first.get("artist", ""),
                                        title=first.get("title", ""),
                                        album=first.get("album", ""),
                                        cover_url=first.get("cover_url", ""),
                                        score=float(first.get("score", 0.0)),
                                        reason=reason,
                                    )
                                    return

                            final_name = mp3_organizer.nfc(os.path.basename(processed_mp3))
                            final_path = unique_path(output_dir, final_name)
                            safe_move(processed_mp3, final_path)

                            # Move per-song cover into output_dir/covers/
                            if save_covers:
                                src_covers = os.path.join(os.path.dirname(processed_mp3), "covers")
                                if os.path.isdir(src_covers):
                                    dst_covers = os.path.join(output_dir, "covers")
                                    os.makedirs(dst_covers, exist_ok=True)
                                    final_stem = os.path.splitext(os.path.basename(final_path))[0]
                                    for cf in os.listdir(src_covers):
                                        if cf.lower().endswith((".jpg", ".jpeg", ".png")):
                                            ext = os.path.splitext(cf)[1]
                                            safe_move(os.path.join(src_covers, cf), os.path.join(dst_covers, f"{final_stem}{ext}"))
                        else:
                            # In-place single file: find the renamed file matching new stem or original
                            new_stem = mp3_organizer.sanitize_filename(
                                settings["filename_format"].format(
                                    artist=first.get("artist", ""),
                                    title=first.get("title", ""),
                                    album=first.get("album", ""),
                                ).strip(" -")
                            )
                            candidate = os.path.join(os.path.dirname(target), f"{new_stem}.mp3")
                            final_path = candidate if os.path.isfile(candidate) else target
                            vrc = mp3_organizer.verify_target(final_path, verify_min_res, None)
                            if vrc != 0:
                                raise RuntimeError("فشل التحقق التلقائي من الملف المعالج")
                            self.db.mark_file_processed(final_path, job_id=job_id)

                        updated = self.db.update_job(
                            job_id,
                            status="done",
                            final_name=os.path.basename(final_path),
                            final_path=final_path,
                            artist=first.get("artist", ""),
                            title=first.get("title", ""),
                            album=first.get("album", ""),
                            cover_url=first.get("cover_url", ""),
                            confidence="HIGH",
                            score=float(first.get("score", 0.0)),
                        )
                        if updated:
                            self._emit_notify(updated, None)
                else:
                    # Send to review without corrupting uncertain tracks
                    if mode == "move":
                        if is_dir:
                            review_dest = unique_path(review_dir, f"job_{job_id}_{os.path.basename(target)}")
                            safe_move(target, review_dest)
                            review_target = review_dest
                            manifest_path = os.path.join(review_dest, "plan.json")
                        else:
                            review_box = unique_path(review_dir, f"job_{job_id}")
                            os.makedirs(review_box, exist_ok=True)
                            review_target = os.path.join(review_box, mp3_organizer.nfc(os.path.basename(target)))
                            safe_move(target, review_target)
                            manifest_path = os.path.join(review_box, "plan.json")
                    else:
                        # In-place: keep originals untouched; apply HIGH tracks if it's an album folder
                        if is_dir and high_tracks:
                            mp3_organizer.apply_manifest(manifest, org_args)
                            for ht in high_tracks:
                                stem = mp3_organizer.sanitize_filename(
                                    settings["filename_format"].format(
                                        artist=ht.get("artist", ""),
                                        title=ht.get("title", ""),
                                        album=ht.get("album", ""),
                                    ).strip(" -")
                                )
                                hp = os.path.join(target, f"{stem}.mp3")
                                if os.path.isfile(hp):
                                    self.db.mark_file_processed(hp, job_id=job_id)
                        review_target = target
                        manifest_path = os.path.join(review_dir, f"inplace_job_{job_id}.json")

                    manifest["target"] = review_target
                    manifest["base_dir"] = review_target if os.path.isdir(review_target) else os.path.dirname(review_target)
                    with open(manifest_path, "w", encoding="utf-8") as f:
                        json.dump(manifest, f, ensure_ascii=False, indent=2)

                    review = self.db.create_review_item(
                        job_id=job_id,
                        target_path=review_target,
                        manifest_path=manifest_path,
                        output_dir=output_dir,
                        mode=mode,
                        lang=lang,
                        save_covers=save_covers,
                    )
                    updated = self.db.update_job(
                        job_id,
                        status="review",
                        review_path=review_target,
                        artist=first.get("artist", ""),
                        title=first.get("title", ""),
                        album=first.get("album", ""),
                        confidence=first.get("confidence", "LOW"),
                        score=float(first.get("score", 0.0)),
                        error_message="بانتظار المراجعة لتأكيد الاسم أو الغلاف",
                    )
                    if updated:
                        self._emit_notify(updated, review)
            except Exception as e:
                logger.error("Job %s failed: %s\n%s", job_id, e, traceback.format_exc())
                updated = self.db.update_job(job_id, status="failed", error_message=str(e)[:500])
                if updated:
                    self._emit_notify(updated, None)
            finally:
                if work_dir and os.path.isdir(work_dir):
                    shutil.rmtree(work_dir, ignore_errors=True)

    def apply_review(
        self,
        review_id: int,
        tracks_update: list[dict[str, Any]],
        album_cover_url: str | None = None,
    ) -> dict[str, Any]:
        with self._process_lock:
            review = self.db.get_review_item(review_id)
            if not review:
                raise FileNotFoundError("عنصر المراجعة غير موجود")
            if review["status"] != "pending":
                raise ValueError("تم التعامل مع عنصر المراجعة مسبقاً")

            manifest_path = review["manifest_path"]
            target_path = review["target_path"]
            if not os.path.isfile(manifest_path):
                raise FileNotFoundError("ملف الخطة plan.json غير موجود")
            if not os.path.exists(target_path):
                raise FileNotFoundError("ملف الأغنية غير موجود على القرص")

            with open(manifest_path, "r", encoding="utf-8") as f:
                manifest = json.load(f)

            update_by_file = {
                mp3_organizer.nfc(str(u.get("source_file", ""))): u
                for u in (tracks_update or [])
                if u.get("source_file")
            }

            for t in manifest.get("tracks", []):
                key = mp3_organizer.nfc(str(t.get("source_file", "")))
                u = update_by_file.get(key)
                if not u:
                    continue
                if "artist" in u and u["artist"] is not None:
                    t["artist"] = str(u["artist"]).strip()
                if "title" in u and u["title"] is not None:
                    t["title"] = str(u["title"]).strip()
                if "album" in u and u["album"] is not None:
                    t["album"] = str(u["album"]).strip()
                if "cover_url" in u and u["cover_url"] is not None:
                    t["cover_url"] = str(u["cover_url"]).strip()
                if "crop" in u and u["crop"] is not None:
                    t["crop"] = str(u["crop"]).strip()
                t["confidence"] = "MANUAL"

            if album_cover_url:
                manifest["album_poster"] = {
                    "mode": "explicit",
                    "url": album_cover_url.strip(),
                    "album": "",
                    "status": "ready",
                }

            settings = config.get_settings()
            lang = review["lang"] or settings["default_lang"]
            save_covers = bool(review["save_covers"])
            output_dir = review["output_dir"] or config.DEFAULT_DONE_DIR
            is_dir = os.path.isdir(target_path)

            org_args = _make_org_args(
                target_path,
                lang=lang,
                save_covers=save_covers,
                fetch_album_poster=bool(settings["fetch_album_poster"]),
                cover_format=settings["cover_format"],
                # Relax min resolution for manually selected/uploaded covers (200px+)
                min_res=min(200, int(settings["min_res"])),
                filename_format=settings["filename_format"],
                update_album=bool(settings["update_album"]),
                allow_low_confidence=True,
                album_cover_url=album_cover_url or None,
            )

            error_out: list[str] = []
            rc = mp3_organizer.apply_manifest(manifest, org_args, error_out=error_out)
            if rc != 0:
                raise RuntimeError(error_out[0] if error_out else "فشل تطبيق التعديلات على الملف (تحقق من رابط الغلاف والدقة)")

            first = manifest["tracks"][0]
            if review["mode"] == "move":
                os.makedirs(output_dir, exist_ok=True)
                if is_dir:
                    if os.path.isfile(manifest_path):
                        os.remove(manifest_path)
                    final_path = unique_path(output_dir, os.path.basename(target_path))
                    safe_move(target_path, final_path)
                else:
                    box = os.path.dirname(target_path)
                    mp3s = _list_mp3_files(box)
                    if not mp3s:
                        raise RuntimeError("لم يتم العثور على الملف بعد التطبيق")
                    processed_mp3 = mp3s[0]
                    if settings.get("duplicate_detection", True):
                        dup_hit = _find_existing_duplicate(
                            output_dir,
                            processed_mp3,
                            first.get("artist", ""),
                            first.get("title", ""),
                        )
                        if dup_hit:
                            ex_path, reason = dup_hit
                            dup_job = self._isolate_as_duplicate(
                                job_id=review["job_id"],
                                processed_mp3=processed_mp3,
                                src_covers_dir=os.path.join(box, "covers"),
                                existing_path=ex_path,
                                output_dir=output_dir,
                                artist=first.get("artist", ""),
                                title=first.get("title", ""),
                                album=first.get("album", ""),
                                cover_url=first.get("cover_url", ""),
                                score=float(first.get("score", 0.0)),
                                reason=reason,
                            )
                            if box != output_dir and os.path.isdir(box):
                                shutil.rmtree(box, ignore_errors=True)
                            self.db.update_review_status(review_id, "applied")
                            return {"ok": True, "duplicate": True, "job": dup_job, "final_path": dup_job.get("final_path", "")}

                    final_name = mp3_organizer.nfc(os.path.basename(processed_mp3))
                    final_path = unique_path(output_dir, final_name)
                    safe_move(processed_mp3, final_path)

                    if save_covers:
                        src_covers = os.path.join(box, "covers")
                        if os.path.isdir(src_covers):
                            dst_covers = os.path.join(output_dir, "covers")
                            os.makedirs(dst_covers, exist_ok=True)
                            final_stem = os.path.splitext(os.path.basename(final_path))[0]
                            for cf in os.listdir(src_covers):
                                if cf.lower().endswith((".jpg", ".jpeg", ".png")):
                                    ext = os.path.splitext(cf)[1]
                                    safe_move(os.path.join(src_covers, cf), os.path.join(dst_covers, f"{final_stem}{ext}"))
                    if box != output_dir and os.path.isdir(box):
                        shutil.rmtree(box, ignore_errors=True)
            else:
                if is_dir:
                    final_path = target_path
                    for mp3_f in _list_mp3_files(target_path):
                        self.db.mark_file_processed(mp3_f, job_id=review["job_id"])
                else:
                    new_stem = mp3_organizer.sanitize_filename(
                        settings["filename_format"].format(
                            artist=first.get("artist", ""),
                            title=first.get("title", ""),
                            album=first.get("album", ""),
                        ).strip(" -")
                    )
                    candidate = os.path.join(os.path.dirname(target_path), f"{new_stem}.mp3")
                    final_path = candidate if os.path.isfile(candidate) else target_path
                    self.db.mark_file_processed(final_path, job_id=review["job_id"])
                if os.path.isfile(manifest_path):
                    os.remove(manifest_path)

            self.db.update_review_status(review_id, "applied")
            updated_job = self.db.update_job(
                review["job_id"],
                status="done",
                final_name=os.path.basename(final_path),
                final_path=final_path,
                artist=first.get("artist", ""),
                title=first.get("title", ""),
                album=first.get("album", ""),
                cover_url=first.get("cover_url", ""),
                confidence="MANUAL",
                error_message="",
            )
            if updated_job:
                self._emit_notify(updated_job, None)
            return {"ok": True, "job": updated_job, "final_path": final_path}

    def analyze_review_with_ai(self, review_id: int) -> dict[str, Any]:
        with self._process_lock:
            review = self.db.get_review_item(review_id)
            if not review:
                raise FileNotFoundError("عنصر المراجعة غير موجود")
            if review["status"] != "pending":
                raise ValueError("تم التعامل مع عنصر المراجعة مسبقاً")

            settings = config.get_settings(masked=False)
            api_key = (settings.get("gemini_api_key") or "").strip()
            if not api_key:
                raise ValueError("يرجى إدخال وحفظ مفتاح Gemini API أولاً من تبويب الإعدادات")

            manifest_path = review["manifest_path"]
            target_path = review["target_path"]
            if not os.path.isfile(manifest_path):
                raise FileNotFoundError("ملف الخطة plan.json غير موجود")

            with open(manifest_path, "r", encoding="utf-8") as f:
                manifest = json.load(f)

            base_dir = target_path if os.path.isdir(target_path) else os.path.dirname(target_path)
            lang = review["lang"] or settings["default_lang"]
            model = settings.get("gemini_model") or "gemini-flash-latest"

            resolved_count = 0
            matched_covers = 0
            for entry in manifest.get("tracks", []):
                src_path = os.path.join(base_dir, entry["source_file"])
                info: dict[str, Any] = {"duration": float(entry.get("duration", 0) or 0)}
                if os.path.isfile(src_path):
                    try:
                        info = mp3_organizer.read_mp3_info(src_path)
                    except Exception:
                        pass

                ai_res = ai_resolver.resolve_track_metadata(
                    raw_filename=entry["source_file"],
                    info=info,
                    current_entry=entry,
                    lang=lang,
                    api_key=api_key,
                    model=model,
                )
                if not ai_res:
                    continue

                resolved_count += 1
                entry["is_arabic"] = ai_res["is_arabic"]
                rematch = mp3_organizer.find_best_match(
                    ai_res["artist"],
                    ai_res["title"],
                    float(info.get("duration", 0) or 0),
                    lang,
                )
                if not rematch and ai_res.get("search_query"):
                    cands = mp3_organizer.search_cover_candidates(ai_res["search_query"], lang=lang, limit=4)
                    if cands:
                        top = cands[0]
                        rematch = {
                            "source": top.get("source", ""),
                            "artist": top.get("artist", ""),
                            "title": top.get("title", ""),
                            "album": top.get("album", ""),
                            "cover_url": top.get("cover_url", ""),
                            "score": 0.6,
                        }

                if lang in ("smart-ar", "ar"):
                    if ai_res["is_arabic"]:
                        entry["artist"] = ai_res["artist"] if mp3_organizer.has_arabic(ai_res["artist"]) else ((rematch or {}).get("artist") or ai_res["artist"])
                        entry["title"] = ai_res["title"] if mp3_organizer.has_arabic(ai_res["title"]) else ((rematch or {}).get("title") or ai_res["title"])
                    else:
                        entry["artist"] = ((rematch or {}).get("artist") if lang == "smart-ar" else "") or ai_res["artist"]
                        entry["title"] = ((rematch or {}).get("title") if lang == "smart-ar" else "") or ai_res["title"]
                elif lang != "keep":
                    entry["artist"] = (rematch or {}).get("artist") or ai_res["artist"]
                    entry["title"] = (rematch or {}).get("title") or ai_res["title"]

                if rematch and rematch.get("cover_url"):
                    entry["cover_url"] = rematch["cover_url"]
                    entry["matched_album"] = rematch.get("album", "")
                    if not entry.get("album") or settings.get("update_album"):
                        entry["album"] = rematch.get("album", "")
                    score = float(rematch.get("score", 0.0) or 0.0)
                    entry["score"] = score
                    entry["confidence"] = "HIGH" if score >= mp3_organizer.CONFIDENCE_THRESHOLD else "LOW"
                    entry["source"] = f"ai+{rematch.get('source', '')}"
                    matched_covers += 1
                else:
                    entry["source"] = "ai_suggestion"

            if manifest.get("is_dir"):
                manifest["album_poster"] = mp3_organizer.detect_album_poster(
                    True, manifest.get("tracks", []), None
                )

            with open(manifest_path, "w", encoding="utf-8") as f:
                json.dump(manifest, f, ensure_ascii=False, indent=2)

            tracks = manifest.get("tracks", [])
            if tracks:
                first = tracks[0]
                self.db.update_job(
                    review["job_id"],
                    artist=first.get("artist", ""),
                    title=first.get("title", ""),
                    album=first.get("album", ""),
                    cover_url=first.get("cover_url", ""),
                    confidence=first.get("confidence", "LOW"),
                    score=float(first.get("score", 0.0) or 0.0),
                )

            return {
                "ok": True,
                "resolved_count": resolved_count,
                "matched_covers": matched_covers,
                "tracks": tracks,
                "album_poster": manifest.get("album_poster", {}),
            }

    def edit_done_job(
        self,
        job_id: int,
        *,
        artist: str | None = None,
        title: str | None = None,
        album: str | None = None,
        cover_url: str | None = None,
        crop: str = "",
    ) -> dict[str, Any]:
        with self._process_lock:
            job = self.db.get_job(job_id)
            if not job:
                raise FileNotFoundError("الأغنية غير موجودة")
            if job["status"] != "done":
                raise ValueError("يمكن تعديل الأغاني المكتملة فقط")
            final_path = job.get("final_path") or ""
            if not final_path or not os.path.exists(final_path):
                raise FileNotFoundError("ملف الأغنية غير موجود على القرص")
            if not os.path.isfile(final_path) or not final_path.lower().endswith(".mp3"):
                raise ValueError("التعديل المباشر يدعم ملفات MP3 المفردة حالياً")

            settings = config.get_settings(masked=False)
            info = mp3_organizer.read_mp3_info(final_path)
            base_dir = os.path.dirname(final_path)
            old_name = mp3_organizer.nfc(os.path.basename(final_path))
            old_stem = os.path.splitext(old_name)[0]

            new_artist = (artist if artist is not None else (info["artist"] or job.get("artist") or "")).strip()
            new_title = (title if title is not None else (info["title"] or job.get("title") or "")).strip()
            new_album = (album if album is not None else (info["album"] or job.get("album") or "")).strip()
            eff_cover = (cover_url or "").strip()
            eff_crop = (crop or "").strip()

            temp_cover_dir = os.path.realpath(os.path.join(config.STAGING_DIR, "edit_covers"))
            is_temp_local_cover = bool(
                eff_cover
                and os.path.isfile(eff_cover)
                and os.path.realpath(eff_cover).startswith(temp_cover_dir + os.sep)
            )

            formatted = settings["filename_format"].format(
                artist=new_artist,
                title=new_title,
                album=new_album,
            ).strip(" -")
            new_stem = mp3_organizer.sanitize_filename(formatted) if (new_artist or new_title) else old_stem

            target_candidate = os.path.join(base_dir, f"{new_stem}.mp3")
            has_collision = (
                mp3_organizer.nfc(new_stem.lower()) != mp3_organizer.nfc(old_stem.lower())
                and os.path.exists(target_candidate)
                and os.path.realpath(target_candidate) != os.path.realpath(final_path)
            )

            manifest = {
                "target": final_path,
                "is_dir": False,
                "base_dir": base_dir,
                "album_poster": {},
                "tracks": [
                    {
                        "source_file": old_name,
                        "duration": round(info["duration"], 2),
                        "artist": new_artist,
                        "title": new_title,
                        "album": new_album,
                        "cover_url": eff_cover,
                        "crop": eff_crop,
                        "confidence": "MANUAL",
                    }
                ],
            }

            org_args = _make_org_args(
                final_path,
                lang="smart-ar",
                save_covers=bool(settings["save_covers"]),
                fetch_album_poster=False,
                cover_format=settings["cover_format"],
                min_res=min(200, int(settings["min_res"])),
                filename_format=settings["filename_format"],
                update_album=bool(album is not None),
                allow_low_confidence=True,
            )
            if has_collision:
                org_args.no_rename = True

            try:
                error_out: list[str] = []
                rc = mp3_organizer.apply_manifest(manifest, org_args, error_out=error_out)
                if rc != 0:
                    raise RuntimeError(error_out[0] if error_out else "فشل حفظ التعديلات على الملف")

                if has_collision:
                    new_final_path = unique_path(base_dir, f"{new_stem}.mp3")
                    safe_move(final_path, new_final_path)
                    # Keep matching covers/ image synced if present
                    covers_dir = os.path.join(base_dir, "covers")
                    if os.path.isdir(covers_dir):
                        new_final_stem = os.path.splitext(os.path.basename(new_final_path))[0]
                        for ext in (".jpg", ".jpeg", ".png"):
                            old_cov = os.path.join(covers_dir, old_stem + ext)
                            if os.path.isfile(old_cov):
                                safe_move(old_cov, os.path.join(covers_dir, new_final_stem + ext))
                                break
                else:
                    candidate = os.path.join(base_dir, f"{new_stem}.mp3")
                    new_final_path = candidate if os.path.isfile(candidate) else final_path
            finally:
                if is_temp_local_cover and os.path.isfile(eff_cover):
                    try:
                        os.remove(eff_cover)
                    except OSError:
                        pass

            # Re-sync processed fingerprint if needed
            try:
                self.db.mark_file_processed(new_final_path, job_id=job_id)
            except Exception:
                pass

            update_fields: dict[str, Any] = {
                "final_name": mp3_organizer.nfc(os.path.basename(new_final_path)),
                "final_path": new_final_path,
                "artist": new_artist,
                "title": new_title,
                "album": new_album,
                "confidence": "MANUAL",
                "error_message": "",
            }
            if eff_cover and eff_cover.startswith(("http://", "https://")):
                update_fields["cover_url"] = eff_cover
            elif is_temp_local_cover:
                update_fields["cover_url"] = ""

            updated_job = self.db.update_job(job_id, **update_fields)
            if updated_job:
                notify_payload = dict(updated_job)
                notify_payload["_is_edit"] = True
                self._emit_notify(notify_payload, None)
            return {"ok": True, "job": updated_job, "final_path": new_final_path}

    def _cleanup_dup_box(self, dup_path: str) -> None:
        dup_root = os.path.realpath(config.DEFAULT_DUPLICATES_DIR)
        parent = os.path.dirname(os.path.realpath(dup_path))
        if parent.startswith(dup_root + os.sep) and os.path.isdir(parent):
            shutil.rmtree(parent, ignore_errors=True)
        elif os.path.isfile(dup_path):
            try:
                os.remove(dup_path)
            except OSError:
                pass

    def delete_duplicate(self, dup_id: int) -> dict[str, Any]:
        with self._process_lock:
            dup = self.db.get_duplicate_item(dup_id)
            if not dup:
                raise FileNotFoundError("العنصر المكرر غير موجود")
            if dup["status"] != "pending":
                raise ValueError("تم التعامل مع هذا العنصر مسبقاً")
            self._cleanup_dup_box(dup["duplicate_path"])
            self.db.update_duplicate_status(dup_id, "deleted")
            self.db.update_job(dup["job_id"], status="skipped", error_message="تم حذف النسخة المكررة")
            return {"ok": True}

    def replace_with_duplicate(self, dup_id: int) -> dict[str, Any]:
        with self._process_lock:
            dup = self.db.get_duplicate_item(dup_id)
            if not dup:
                raise FileNotFoundError("العنصر المكرر غير موجود")
            if dup["status"] != "pending":
                raise ValueError("تم التعامل مع هذا العنصر مسبقاً")
            dup_path = dup["duplicate_path"]
            ex_path = dup["existing_path"]
            out_dir = dup["output_dir"] or config.DEFAULT_DONE_DIR
            if not os.path.isfile(dup_path):
                raise FileNotFoundError("ملف النسخة المكررة غير موجود على القرص")
            os.makedirs(out_dir, exist_ok=True)
            final_name = mp3_organizer.nfc(os.path.basename(dup_path))
            final_path = os.path.join(out_dir, final_name)

            # Remove old existing file & old cover if filename differs
            old_stem = os.path.splitext(os.path.basename(ex_path))[0]
            new_stem = os.path.splitext(final_name)[0]
            if ex_path and os.path.isfile(ex_path) and os.path.realpath(ex_path) != os.path.realpath(final_path):
                try:
                    os.remove(ex_path)
                except OSError:
                    pass
                covers_dir = os.path.join(out_dir, "covers")
                if os.path.isdir(covers_dir) and old_stem != new_stem:
                    for ext in (".jpg", ".jpeg", ".png"):
                        old_cov = os.path.join(covers_dir, old_stem + ext)
                        if os.path.isfile(old_cov):
                            try:
                                os.remove(old_cov)
                            except OSError:
                                pass

            safe_move(dup_path, final_path)
            settings = config.get_settings(masked=False)
            dup_cov = dup.get("duplicate_cover_path") or ""
            if settings.get("save_covers") and dup_cov and os.path.isfile(dup_cov):
                dst_covers = os.path.join(out_dir, "covers")
                os.makedirs(dst_covers, exist_ok=True)
                ext = os.path.splitext(dup_cov)[1]
                safe_move(dup_cov, os.path.join(dst_covers, f"{new_stem}{ext}"))

            self._cleanup_dup_box(dup_path)
            self.db.update_duplicate_status(dup_id, "replaced")
            if dup.get("existing_job_id"):
                self.db.update_job(
                    int(dup["existing_job_id"]),
                    status="skipped",
                    error_message="تم استبدالها بنسخة أحدث من تبويب المكرر",
                )
            updated_job = self.db.update_job(
                dup["job_id"],
                status="done",
                final_name=final_name,
                final_path=final_path,
                error_message="",
            )
            if updated_job:
                notify_payload = dict(updated_job)
                notify_payload["_is_edit"] = True
                self._emit_notify(notify_payload, None)
            return {"ok": True, "final_path": final_path, "job": updated_job}

    def keep_both_duplicate(self, dup_id: int) -> dict[str, Any]:
        with self._process_lock:
            dup = self.db.get_duplicate_item(dup_id)
            if not dup:
                raise FileNotFoundError("العنصر المكرر غير موجود")
            if dup["status"] != "pending":
                raise ValueError("تم التعامل مع هذا العنصر مسبقاً")
            dup_path = dup["duplicate_path"]
            out_dir = dup["output_dir"] or config.DEFAULT_DONE_DIR
            if not os.path.isfile(dup_path):
                raise FileNotFoundError("ملف النسخة المكررة غير موجود على القرص")
            final_name_req = mp3_organizer.nfc(os.path.basename(dup_path))
            final_path = unique_path(out_dir, final_name_req)
            final_name = os.path.basename(final_path)
            new_stem = os.path.splitext(final_name)[0]

            safe_move(dup_path, final_path)
            settings = config.get_settings(masked=False)
            dup_cov = dup.get("duplicate_cover_path") or ""
            if settings.get("save_covers") and dup_cov and os.path.isfile(dup_cov):
                dst_covers = os.path.join(out_dir, "covers")
                os.makedirs(dst_covers, exist_ok=True)
                ext = os.path.splitext(dup_cov)[1]
                safe_move(dup_cov, os.path.join(dst_covers, f"{new_stem}{ext}"))

            self._cleanup_dup_box(dup_path)
            self.db.update_duplicate_status(dup_id, "kept_both")
            updated_job = self.db.update_job(
                dup["job_id"],
                status="done",
                final_name=final_name,
                final_path=final_path,
                error_message="",
            )
            if updated_job:
                notify_payload = dict(updated_job)
                notify_payload["_is_edit"] = True
                self._emit_notify(notify_payload, None)
            return {"ok": True, "final_path": final_path, "job": updated_job}

    def dismiss_review(self, review_id: int) -> bool:
        review = self.db.get_review_item(review_id)
        if not review:
            return False
        self.db.update_review_status(review_id, "dismissed")
        self.db.update_job(review["job_id"], status="skipped", error_message="تم التجاهل من المراجعة")
        return True
