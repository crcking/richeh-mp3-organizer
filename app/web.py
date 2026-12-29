"""FastAPI Web UI and REST API for MP3 Organizer."""

from __future__ import annotations

import json
import logging
import os
import subprocess
import tempfile
import time
from contextlib import asynccontextmanager
from typing import Any

import mp3_organizer
from fastapi import FastAPI, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from app import ai_resolver, config, downloader, plex_client
from app.db import Database
from app.plex_client import PlexNotifier
from app.processor import ProcessorService, derive_youtube_thumbnail, unique_path
from app.telegram_bot import TelegramBotService
from app.watcher import FolderWatcher

logger = logging.getLogger(__name__)

STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")


class DownloadUrlRequest(BaseModel):
    url: str
    lang: str | None = None


class WatchFolderRequest(BaseModel):
    name: str | None = None
    path: str
    mode: str = "move"
    output_dir: str | None = None
    review_dir: str | None = None
    recursive: bool = True
    lang: str = "smart-ar"
    save_covers: bool = True
    enabled: bool = True


class WatchFolderUpdateRequest(BaseModel):
    name: str | None = None
    path: str | None = None
    mode: str | None = None
    output_dir: str | None = None
    review_dir: str | None = None
    recursive: bool | None = None
    lang: str | None = None
    save_covers: bool | None = None
    enabled: bool | None = None


class ReviewTrackUpdate(BaseModel):
    source_file: str
    artist: str | None = None
    title: str | None = None
    album: str | None = None
    cover_url: str | None = None
    crop: str | None = None


class ReviewApplyRequest(BaseModel):
    tracks: list[ReviewTrackUpdate]
    album_cover_url: str | None = None


class GeminiTestRequest(BaseModel):
    api_key: str | None = None
    model: str | None = None


class PlexRequest(BaseModel):
    plex_url: str | None = None
    plex_token: str | None = None
    plex_section_id: str | None = None
    plex_scan_path: str | None = None
    force: bool = False


class JobEditRequest(BaseModel):
    artist: str | None = None
    title: str | None = None
    album: str | None = None
    cover_url: str | None = None
    crop: str | None = ""


def create_app() -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        config.ensure_dirs()
        db = Database(config.DB_PATH)
        processor = ProcessorService(db)
        watcher = FolderWatcher(db, processor)
        tg_bot = TelegramBotService(db, processor)
        plex = PlexNotifier(processor)

        app.state.db = db
        app.state.processor = processor
        app.state.watcher = watcher
        app.state.tg_bot = tg_bot
        app.state.plex = plex

        processor.start()
        watcher.start()
        tg_bot.start_or_reload()
        try:
            yield
        finally:
            plex.stop()
            tg_bot.stop()
            watcher.stop()
            processor.stop()
            db.close()

    app = FastAPI(title="Richeh MP3 Organizer", version="1.0.0", lifespan=lifespan)

    def _db() -> Database:
        return app.state.db

    def _processor() -> ProcessorService:
        return app.state.processor

    def _watcher() -> FolderWatcher:
        return app.state.watcher

    def _tg() -> TelegramBotService:
        return app.state.tg_bot

    def _plex() -> PlexNotifier:
        return app.state.plex

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        return {"status": "healthy"}

    @app.get("/api/stats")
    def stats() -> dict[str, Any]:
        s = _db().get_stats()
        s["telegram"] = _tg().status()
        s["plex"] = _plex().status()
        s["ytdlp"] = downloader.get_ytdlp_status()
        settings = config.get_settings(masked=True)
        s["gemini_configured"] = bool(settings["gemini_api_key_set"] and settings["gemini_enabled"])
        return s

    @app.get("/api/jobs")
    def list_jobs(status: str | None = Query(None), limit: int = Query(100, ge=1, le=500)) -> list[dict[str, Any]]:
        return _db().list_jobs(status=status or None, limit=limit)

    @app.get("/api/jobs/{job_id}/cover")
    def job_cover(job_id: int):
        job = _db().get_job(job_id)
        if not job:
            raise HTTPException(404, "المهمة غير موجودة")
        final_path = job.get("final_path") or ""
        if final_path and os.path.isdir(final_path):
            for name in ("cover.jpg", "cover.png"):
                p = os.path.join(final_path, name)
                if os.path.isfile(p):
                    return FileResponse(p)
        if final_path and os.path.isfile(final_path) and final_path.lower().endswith(".mp3"):
            # First check matching covers/ file
            stem = os.path.splitext(os.path.basename(final_path))[0]
            covers_dir = os.path.join(os.path.dirname(final_path), "covers")
            for ext in (".jpg", ".jpeg", ".png"):
                cp = os.path.join(covers_dir, stem + ext)
                if os.path.isfile(cp):
                    return FileResponse(cp)
            # Extract embedded art to a temporary file
            fd, tmp_jpg = tempfile.mkstemp(prefix="job_cov_", suffix=".jpg")
            os.close(fd)
            proc = subprocess.run(
                ["ffmpeg", "-y", "-v", "error", "-i", final_path, "-an", "-vcodec", "copy", tmp_jpg],
                capture_output=True,
                timeout=10,
            )
            if proc.returncode == 0 and os.path.getsize(tmp_jpg) > 1000:
                from starlette.background import BackgroundTask

                return FileResponse(
                    tmp_jpg,
                    media_type="image/jpeg",
                    background=BackgroundTask(lambda p=tmp_jpg: os.path.exists(p) and os.remove(p)),
                )
            if os.path.exists(tmp_jpg):
                os.remove(tmp_jpg)
        if job.get("cover_url"):
            return RedirectResponse(job["cover_url"])
        raise HTTPException(404, "لا يوجد غلاف")

    @app.get("/api/jobs/{job_id}/edit-info")
    def job_edit_info(job_id: int) -> dict[str, Any]:
        job = _db().get_job(job_id)
        if not job:
            raise HTTPException(404, "المهمة غير موجودة")
        final_path = job.get("final_path") or ""
        is_mp3 = bool(final_path and os.path.isfile(final_path) and final_path.lower().endswith(".mp3"))
        artist = job.get("artist") or ""
        title = job.get("title") or ""
        album = job.get("album") or ""
        if is_mp3:
            try:
                info = mp3_organizer.read_mp3_info(final_path)
                artist = info.get("artist") or artist
                title = info.get("title") or title
                album = info.get("album") or album
            except Exception:
                pass
        return {
            "job_id": job_id,
            "final_name": job.get("final_name") or job.get("original_name") or "",
            "artist": artist,
            "title": title,
            "album": album,
            "cover_preview_url": f"/api/jobs/{job_id}/cover?v={int(time.time() * 1000)}",
            "audio_url": f"/api/jobs/{job_id}/audio",
            "video_thumbnail_url": derive_youtube_thumbnail(job.get("original_name") or ""),
            "can_edit": job.get("status") == "done" and is_mp3,
        }

    @app.get("/api/jobs/{job_id}/audio")
    def job_audio(job_id: int):
        job = _db().get_job(job_id)
        if not job:
            raise HTTPException(404, "المهمة غير موجودة")
        final_path = job.get("final_path") or ""
        if not final_path or not os.path.isfile(final_path) or not final_path.lower().endswith(".mp3"):
            raise HTTPException(404, "الملف الصوتي غير موجود")
        if not config.is_path_within_roots(final_path):
            raise HTTPException(403, "غير مسموح بالوصول لهذا المسار")
        return FileResponse(final_path, media_type="audio/mpeg")

    @app.post("/api/jobs/{job_id}/upload-cover")
    async def upload_job_cover(job_id: int, file: UploadFile = File(...)) -> dict[str, Any]:
        job = _db().get_job(job_id)
        if not job:
            raise HTTPException(404, "المهمة غير موجودة")
        raw_name = file.filename or "cover.jpg"
        ext = os.path.splitext(raw_name)[1].lower()
        if ext not in (".jpg", ".jpeg", ".png", ".webp"):
            raise HTTPException(400, "يُسمح فقط بصور JPG أو PNG أو WebP")
        data = await file.read()
        if not data:
            raise HTTPException(400, "ملف الصورة فارغ")
        if len(data) > 15 * 1024 * 1024:
            raise HTTPException(400, "حجم الصورة يتجاوز الحد المسموح (15 ميجابايت)")
        edit_dir = os.path.join(config.STAGING_DIR, "edit_covers")
        os.makedirs(edit_dir, exist_ok=True)
        fname = f"edit_{job_id}_{int(time.time() * 1000)}{ext}"
        saved_path = os.path.join(edit_dir, fname)
        with open(saved_path, "wb") as f:
            f.write(data)
        return {
            "ok": True,
            "cover_path": saved_path,
            "filename": fname,
            "preview_url": f"/api/staging/cover-file/{fname}",
        }

    @app.get("/api/staging/cover-file/{filename}")
    def staging_cover_file(filename: str):
        if "/" in filename or "\\" in filename or ".." in filename:
            raise HTTPException(400, "اسم ملف غير صالح")
        base_dir = os.path.realpath(os.path.join(config.STAGING_DIR, "edit_covers"))
        cand = os.path.realpath(os.path.join(base_dir, filename))
        if not (cand == base_dir or cand.startswith(base_dir + os.sep)):
            raise HTTPException(403, "غير مسموح بالوصول لهذا المسار")
        if not os.path.isfile(cand) or not cand.lower().endswith((".jpg", ".jpeg", ".png", ".webp")):
            raise HTTPException(404, "ملف الصورة غير موجود")
        return FileResponse(cand)

    @app.post("/api/jobs/{job_id}/edit")
    def edit_job(job_id: int, req: JobEditRequest) -> dict[str, Any]:
        try:
            return _processor().edit_done_job(
                job_id,
                artist=req.artist,
                title=req.title,
                album=req.album,
                cover_url=req.cover_url,
                crop=req.crop or "",
            )
        except FileNotFoundError as e:
            raise HTTPException(404, str(e))
        except ValueError as e:
            raise HTTPException(400, str(e))
        except Exception as e:
            raise HTTPException(500, str(e))

    @app.post("/api/upload")
    async def upload_mp3(
        files: list[UploadFile] = File(...),
        album_name: str = Form(""),
        lang: str = Form(""),
    ) -> dict[str, Any]:
        if not files:
            raise HTTPException(400, "لم يتم إرفاق أي ملف")
        valid_files = [f for f in files if (f.filename or "").lower().endswith(".mp3")]
        if not valid_files:
            raise HTTPException(400, "يُسمح فقط برفع ملفات بصيغة .mp3")

        settings = config.get_settings()
        eff_lang = lang if lang in config.VALID_LANGS else settings["default_lang"]
        os.makedirs(config.STAGING_DIR, exist_ok=True)
        jobs = []

        if len(valid_files) > 1 or album_name.strip():
            folder_title = mp3_organizer.sanitize_filename(album_name.strip() or "Album Upload")
            album_dir = unique_path(config.STAGING_DIR, folder_title)
            os.makedirs(album_dir, exist_ok=True)
            for uf in valid_files:
                fname = mp3_organizer.nfc(os.path.basename(uf.filename or "track.mp3"))
                dst = unique_path(album_dir, fname)
                with open(dst, "wb") as out:
                    while chunk := await uf.read(1024 * 1024):
                        out.write(chunk)
            job = _processor().enqueue_path(
                album_dir,
                origin="web_upload",
                lang=eff_lang,
                mode="move",
            )
            if job:
                jobs.append(job)
        else:
            uf = valid_files[0]
            fname = mp3_organizer.nfc(os.path.basename(uf.filename or "track.mp3"))
            dst = unique_path(config.STAGING_DIR, fname)
            with open(dst, "wb") as out:
                while chunk := await uf.read(1024 * 1024):
                    out.write(chunk)
            job = _processor().enqueue_path(
                dst,
                origin="web_upload",
                lang=eff_lang,
                mode="move",
            )
            if job:
                jobs.append(job)

        return {"ok": True, "jobs": jobs}

    @app.post("/api/download-url")
    def download_url(req: DownloadUrlRequest) -> dict[str, Any]:
        try:
            job = _processor().enqueue_url_download(req.url, origin="web_url", lang=req.lang)
            return {"ok": True, "job": job}
        except ValueError as e:
            raise HTTPException(400, str(e))

    # --- Reviews ---
    @app.get("/api/reviews")
    def list_reviews(status: str = Query("pending")) -> list[dict[str, Any]]:
        rows = _db().list_review_items(status=status if status != "all" else None)
        out = []
        for r in rows:
            item = dict(r)
            manifest: dict[str, Any] = {}
            if os.path.isfile(r["manifest_path"]):
                try:
                    with open(r["manifest_path"], "r", encoding="utf-8") as f:
                        manifest = json.load(f)
                except Exception:
                    manifest = {}
            tracks = manifest.get("tracks", [])
            fallback_thumb = derive_youtube_thumbnail(r.get("original_name", ""))
            for t in tracks:
                if not t.get("video_thumbnail_url") and fallback_thumb:
                    t["video_thumbnail_url"] = fallback_thumb
            item["tracks"] = tracks
            item["album_poster"] = manifest.get("album_poster", {})
            out.append(item)
        return out

    @app.post("/api/reviews/{review_id}/upload-cover")
    async def upload_review_cover(review_id: int, file: UploadFile = File(...)) -> dict[str, Any]:
        review = _db().get_review_item(review_id)
        if not review:
            raise HTTPException(404, "عنصر المراجعة غير موجود")
        raw_name = file.filename or "cover.jpg"
        ext = os.path.splitext(raw_name)[1].lower()
        if ext not in (".jpg", ".jpeg", ".png", ".webp"):
            raise HTTPException(400, "يُسمح فقط بصور JPG أو PNG أو WebP")
        data = await file.read()
        if not data:
            raise HTTPException(400, "ملف الصورة فارغ")
        if len(data) > 15 * 1024 * 1024:
            raise HTTPException(400, "حجم الصورة يتجاوز الحد المسموح (15 ميجابايت)")
        target = review["target_path"]
        base_dir = os.path.realpath(target if os.path.isdir(target) else os.path.dirname(target))
        os.makedirs(base_dir, exist_ok=True)
        fname = f"uploaded_cover_{int(time.time() * 1000)}{ext}"
        saved_path = os.path.join(base_dir, fname)
        with open(saved_path, "wb") as f:
            f.write(data)
        return {
            "ok": True,
            "cover_path": saved_path,
            "filename": fname,
            "preview_url": f"/api/reviews/{review_id}/cover-file/{fname}",
        }

    @app.get("/api/reviews/{review_id}/cover-file/{filename}")
    def review_cover_file(review_id: int, filename: str):
        review = _db().get_review_item(review_id)
        if not review:
            raise HTTPException(404, "عنصر المراجعة غير موجود")
        target = review["target_path"]
        base_dir = os.path.realpath(target if os.path.isdir(target) else os.path.dirname(target))
        if "/" in filename or "\\" in filename or ".." in filename:
            raise HTTPException(400, "اسم ملف غير صالح")
        cand = os.path.realpath(os.path.join(base_dir, filename))
        if not (cand == base_dir or cand.startswith(base_dir + os.sep)):
            raise HTTPException(403, "غير مسموح بالوصول لهذا المسار")
        if not os.path.isfile(cand) or not cand.lower().endswith((".jpg", ".jpeg", ".png", ".webp")):
            raise HTTPException(404, "ملف الصورة غير موجود")
        return FileResponse(cand)

    @app.get("/api/reviews/{review_id}/audio/{filename}")
    def review_audio(review_id: int, filename: str):
        review = _db().get_review_item(review_id)
        if not review:
            raise HTTPException(404, "عنصر المراجعة غير موجود")
        target = review["target_path"]
        base_dir = os.path.realpath(target if os.path.isdir(target) else os.path.dirname(target))
        if "/" in filename or "\\" in filename or ".." in filename:
            raise HTTPException(400, "اسم ملف غير صالح")
        cand = os.path.realpath(os.path.join(base_dir, filename))
        if not (cand == base_dir or cand.startswith(base_dir + os.sep)):
            raise HTTPException(403, "غير مسموح بالوصول لهذا المسار")
        if not os.path.isfile(cand) or not cand.lower().endswith(".mp3"):
            raise HTTPException(404, "الملف الصوتي غير موجود")
        return FileResponse(cand, media_type="audio/mpeg")

    @app.post("/api/reviews/{review_id}/apply")
    def apply_review(review_id: int, req: ReviewApplyRequest) -> dict[str, Any]:
        try:
            tracks_data = [t.model_dump(exclude_none=True) for t in req.tracks]
            return _processor().apply_review(
                review_id,
                tracks_data,
                album_cover_url=req.album_cover_url,
            )
        except FileNotFoundError as e:
            raise HTTPException(404, str(e))
        except ValueError as e:
            raise HTTPException(400, str(e))
        except Exception as e:
            raise HTTPException(500, str(e))

    @app.post("/api/reviews/{review_id}/ai-resolve")
    def ai_resolve_review(review_id: int) -> dict[str, Any]:
        try:
            return _processor().analyze_review_with_ai(review_id)
        except FileNotFoundError as e:
            raise HTTPException(404, str(e))
        except ValueError as e:
            raise HTTPException(400, str(e))
        except Exception as e:
            raise HTTPException(500, str(e))

    @app.delete("/api/reviews/{review_id}")
    def dismiss_review(review_id: int) -> dict[str, Any]:
        ok = _processor().dismiss_review(review_id)
        if not ok:
            raise HTTPException(404, "عنصر المراجعة غير موجود")
        return {"ok": True}

    @app.get("/api/covers/search")
    def search_covers(q: str = Query(..., min_length=1), lang: str = Query("smart-ar")) -> dict[str, Any]:
        results = mp3_organizer.search_cover_candidates(q, lang=lang, limit=8)
        return {"results": results}

    # --- Duplicates ---
    @app.get("/api/duplicates")
    def list_duplicates(status: str = Query("pending")) -> list[dict[str, Any]]:
        rows = _db().list_duplicate_items(status=status if status != "all" else None)
        for r in rows:
            r["duplicate_exists"] = bool(r.get("duplicate_path") and os.path.isfile(r["duplicate_path"]))
            r["existing_exists"] = bool(r.get("existing_path") and os.path.isfile(r["existing_path"]))
            r["duplicate_name"] = os.path.basename(r.get("duplicate_path") or "")
            r["existing_name"] = os.path.basename(r.get("existing_path") or "")
        return rows

    @app.get("/api/duplicates/{dup_id}/audio/{which}")
    def duplicate_audio(dup_id: int, which: str):
        dup = _db().get_duplicate_item(dup_id)
        if not dup:
            raise HTTPException(404, "العنصر المكرر غير موجود")
        if which == "duplicate":
            p = dup.get("duplicate_path") or ""
        elif which == "existing":
            p = dup.get("existing_path") or ""
        else:
            raise HTTPException(400, "قيمة غير صالحة")
        if not p or not os.path.isfile(p) or not p.lower().endswith(".mp3"):
            raise HTTPException(404, "الملف الصوتي غير موجود")
        if not config.is_path_within_roots(p):
            raise HTTPException(403, "غير مسموح بالوصول لهذا المسار")
        return FileResponse(p, media_type="audio/mpeg")

    @app.post("/api/duplicates/{dup_id}/delete")
    def delete_duplicate(dup_id: int) -> dict[str, Any]:
        try:
            return _processor().delete_duplicate(dup_id)
        except FileNotFoundError as e:
            raise HTTPException(404, str(e))
        except ValueError as e:
            raise HTTPException(400, str(e))

    @app.post("/api/duplicates/{dup_id}/replace")
    def replace_duplicate(dup_id: int) -> dict[str, Any]:
        try:
            return _processor().replace_with_duplicate(dup_id)
        except FileNotFoundError as e:
            raise HTTPException(404, str(e))
        except ValueError as e:
            raise HTTPException(400, str(e))
        except Exception as e:
            raise HTTPException(500, str(e))

    @app.post("/api/duplicates/{dup_id}/keep-both")
    def keep_both_duplicate(dup_id: int) -> dict[str, Any]:
        try:
            return _processor().keep_both_duplicate(dup_id)
        except FileNotFoundError as e:
            raise HTTPException(404, str(e))
        except ValueError as e:
            raise HTTPException(400, str(e))
        except Exception as e:
            raise HTTPException(500, str(e))

    # --- Watch folders ---
    @app.get("/api/watch-folders")
    def list_watch_folders() -> list[dict[str, Any]]:
        rows = _db().list_watch_folders()
        for r in rows:
            r["exists"] = os.path.isdir(r["path"])
        return rows

    @app.post("/api/watch-folders")
    def create_watch_folder(req: WatchFolderRequest) -> dict[str, Any]:
        path = os.path.abspath(req.path.strip())
        if not config.is_path_within_roots(path):
            raise HTTPException(403, f"المسار يجب أن يكون داخل {config.DATA_DIR} أو {config.WATCH_ROOT}")
        if req.mode not in ("move", "in_place"):
            raise HTTPException(400, "الوضع يجب أن يكون move أو in_place")
        out_dir = os.path.abspath(req.output_dir.strip()) if req.output_dir else config.DEFAULT_DONE_DIR
        rev_dir = os.path.abspath(req.review_dir.strip()) if req.review_dir else config.DEFAULT_REVIEW_DIR
        if not config.is_path_within_roots(out_dir) or not config.is_path_within_roots(rev_dir):
            raise HTTPException(403, "مسار الإخراج أو المراجعة خارج المجلدات المسموح بها")
        try:
            os.makedirs(path, exist_ok=True)
        except OSError:
            pass
        try:
            created = _db().create_watch_folder(
                {
                    "name": req.name,
                    "path": path,
                    "mode": req.mode,
                    "output_dir": out_dir,
                    "review_dir": rev_dir,
                    "recursive": req.recursive,
                    "lang": req.lang,
                    "save_covers": req.save_covers,
                    "enabled": req.enabled,
                }
            )
        except Exception as e:
            raise HTTPException(400, f"تعذر إضافة المجلد: {e}")
        _watcher().trigger_scan_now()
        created["exists"] = os.path.isdir(created["path"])
        return created

    @app.put("/api/watch-folders/{folder_id}")
    def update_watch_folder(folder_id: int, req: WatchFolderUpdateRequest) -> dict[str, Any]:
        patch = req.model_dump(exclude_none=True)
        for key in ("path", "output_dir", "review_dir"):
            if key in patch:
                p = os.path.abspath(str(patch[key]).strip())
                if not config.is_path_within_roots(p):
                    raise HTTPException(403, f"المسار {p} خارج المجلدات المسموح بها")
                patch[key] = p
        updated = _db().update_watch_folder(folder_id, patch)
        if not updated:
            raise HTTPException(404, "المجلد غير موجود")
        _watcher().trigger_scan_now()
        updated["exists"] = os.path.isdir(updated["path"])
        return updated

    @app.delete("/api/watch-folders/{folder_id}")
    def delete_watch_folder(folder_id: int) -> dict[str, Any]:
        if not _db().delete_watch_folder(folder_id):
            raise HTTPException(404, "المجلد غير موجود")
        return {"ok": True}

    @app.post("/api/watch-folders/scan")
    def trigger_scan() -> dict[str, Any]:
        _watcher().trigger_scan_now()
        return {"ok": True}

    @app.get("/api/fs/list")
    def list_fs(path: str | None = Query(None)) -> dict[str, Any]:
        roots = config.get_allowed_fs_roots()
        if not path:
            items = []
            for r in roots:
                items.append(
                    {
                        "name": os.path.basename(r) or r,
                        "path": r,
                        "is_root": True,
                        "exists": os.path.isdir(r),
                    }
                )
            return {"current": "", "parent": "", "roots": roots, "dirs": items}

        target = os.path.realpath(os.path.abspath(path))
        if not config.is_path_within_roots(target, roots):
            raise HTTPException(403, "غير مسموح بتصفح هذا المسار")
        if not os.path.isdir(target):
            raise HTTPException(404, "المجلد غير موجود")

        dirs = []
        try:
            for entry in sorted(os.scandir(target), key=lambda e: e.name.lower()):
                if entry.name.startswith("."):
                    continue
                if entry.is_dir(follow_symlinks=False):
                    dirs.append(
                        {
                            "name": entry.name,
                            "path": entry.path,
                            "is_root": False,
                            "exists": True,
                        }
                    )
        except OSError as e:
            raise HTTPException(500, str(e))

        parent_cand = os.path.dirname(target)
        parent = parent_cand if config.is_path_within_roots(parent_cand, roots) and parent_cand != target else ""
        return {"current": target, "parent": parent, "roots": roots, "dirs": dirs}

    # --- Settings ---
    @app.get("/api/settings")
    def get_settings() -> dict[str, Any]:
        s = config.get_settings(masked=True)
        s["telegram_status"] = _tg().status()
        s["plex_status"] = _plex().status()
        return s

    @app.put("/api/settings")
    def save_settings(patch: dict[str, Any]) -> dict[str, Any]:
        updated = config.update_settings(patch)
        _tg().start_or_reload()
        updated["telegram_status"] = _tg().status()
        updated["plex_status"] = _plex().status()
        return updated

    @app.post("/api/settings/plex-sections")
    def plex_sections(req: PlexRequest) -> dict[str, Any]:
        cur = config.get_settings(masked=False)
        url = (req.plex_url or "").strip() or cur.get("plex_url", "")
        tok = (req.plex_token or "").strip()
        if not tok or "••••" in tok:
            tok = cur.get("plex_token", "")
        return plex_client.test_connection(url, tok)

    @app.post("/api/settings/plex-refresh")
    def plex_refresh(req: PlexRequest) -> dict[str, Any]:
        ok, message = _plex().trigger_now(
            plex_url=req.plex_url,
            token=req.plex_token,
            section_id=req.plex_section_id,
            scan_path=req.plex_scan_path,
            force=bool(req.force),
        )
        return {"ok": ok, "message": message, "plex_status": _plex().status()}

    @app.post("/api/settings/test-gemini")
    def test_gemini(req: GeminiTestRequest) -> dict[str, Any]:
        cur = config.get_settings(masked=False)
        key = (req.api_key or "").strip()
        if not key or "••••" in key:
            key = cur.get("gemini_api_key", "")
        model = (req.model or "").strip() or cur.get("gemini_model", "gemini-flash-latest")
        return ai_resolver.test_gemini_connection(key, model=model)

    @app.post("/api/settings/gemini-models")
    def gemini_models(req: GeminiTestRequest) -> dict[str, Any]:
        cur = config.get_settings(masked=False)
        key = (req.api_key or "").strip()
        if not key or "••••" in key:
            key = cur.get("gemini_api_key", "")
        if not key:
            return {"ok": False, "message": "مفتاح Gemini API غير موجود", "models": []}
        try:
            models = ai_resolver.list_available_models(key)
            return {"ok": True, "models": models}
        except Exception as e:
            return {"ok": False, "message": f"تعذر جلب النماذج: {e}", "models": []}

    # --- yt-dlp tools ---
    @app.get("/api/ytdlp/status")
    def ytdlp_status() -> dict[str, Any]:
        return downloader.get_ytdlp_status()

    @app.post("/api/ytdlp/update")
    def ytdlp_update() -> dict[str, Any]:
        return downloader.update_ytdlp()

    @app.post("/api/ytdlp/cookies")
    async def upload_cookies(file: UploadFile = File(...)) -> dict[str, Any]:
        cf = config.get_settings().get("ytdlp_cookies_file") or os.path.join(config.CONFIG_DIR, "cookies.txt")
        config.ensure_cookies_parent(cf)
        content = await file.read()
        if len(content) > 5 * 1024 * 1024:
            raise HTTPException(400, "حجم ملف cookies.txt كبير جداً")
        with open(cf, "wb") as f:
            f.write(content)
        return {"ok": True, "status": downloader.get_ytdlp_status(cf)}

    @app.delete("/api/ytdlp/cookies")
    def delete_cookies() -> dict[str, Any]:
        cf = config.get_settings().get("ytdlp_cookies_file") or os.path.join(config.CONFIG_DIR, "cookies.txt")
        if os.path.isfile(cf):
            os.remove(cf)
        return {"ok": True, "status": downloader.get_ytdlp_status(cf)}

    # --- Static Frontend ---
    if os.path.isdir(STATIC_DIR):
        app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

        @app.get("/favicon.ico", include_in_schema=False)
        def favicon():
            ico = os.path.join(STATIC_DIR, "favicon.ico")
            if os.path.isfile(ico):
                return FileResponse(ico, media_type="image/x-icon")
            png = os.path.join(STATIC_DIR, "favicon-32x32.png")
            if os.path.isfile(png):
                return FileResponse(png, media_type="image/png")
            raise HTTPException(404)

        @app.get("/")
        def index():
            return FileResponse(os.path.join(STATIC_DIR, "index.html"))

    return app


app = create_app()
