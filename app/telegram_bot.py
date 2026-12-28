"""Isolated optional Telegram Bot (long polling, pure stdlib) integrated with yt-dlp and ProcessorService."""

from __future__ import annotations

import json
import logging
import mimetypes
import os
import re
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

import mp3_organizer

from app import config, downloader
from app.db import Database
from app.processor import ProcessorService

logger = logging.getLogger(__name__)

URL_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
FIX_CMD_RE = re.compile(r"^/fix(?:@\w+)?\s+(\d+)\s+(.+)$", re.IGNORECASE | re.DOTALL)


def _extract_embedded_cover(mp3_path: str, out_jpg: str) -> bool:
    try:
        proc = subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-i", mp3_path, "-an", "-vcodec", "copy", out_jpg],
            capture_output=True,
            timeout=15,
        )
        return proc.returncode == 0 and os.path.isfile(out_jpg) and os.path.getsize(out_jpg) > 1000
    except Exception:
        return False


class TelegramBotService:
    def __init__(self, db: Database, processor: ProcessorService) -> None:
        self.db = db
        self.processor = processor
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._token: str = ""
        self._offset: int = 0
        self._bot_username: str = ""
        self._last_error: str = ""
        self._running: bool = False
        self._lock = threading.RLock()
        self.processor.add_notify_callback(self._on_job_event)

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "configured": bool(config.get_settings().get("telegram_bot_token")),
                "running": self._running,
                "username": self._bot_username,
                "last_error": self._last_error,
            }

    def start_or_reload(self) -> None:
        token = (config.get_settings().get("telegram_bot_token") or "").strip()
        with self._lock:
            if token == self._token and (
                (not token and not self._running)
                or (token and self._thread and self._thread.is_alive())
            ):
                return
        self.stop()
        if not token:
            with self._lock:
                self._token = ""
                self._bot_username = ""
                self._last_error = ""
                self._running = False
            logger.info("TelegramBotService disabled (no token configured)")
            return
        with self._lock:
            self._token = token
            self._stop_event.clear()
            self._last_error = ""
            self._thread = threading.Thread(target=self._poll_loop, name="telegram-bot", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        t = self._thread
        if t and t.is_alive():
            t.join(timeout=8)
        with self._lock:
            self._running = False
            self._thread = None

    # --- Low-level Telegram HTTP helpers ---
    def _api_call(self, method: str, payload: dict[str, Any] | None = None, timeout: int = 35) -> dict[str, Any]:
        token = self._token
        if not token:
            raise RuntimeError("Telegram token not set")
        url = f"https://api.telegram.org/bot{token}/{method}"
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            req = urllib.request.Request(
                url,
                data=data,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
        else:
            req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def _send_message(self, chat_id: int | str, text: str) -> None:
        try:
            self._api_call(
                "sendMessage",
                {"chat_id": chat_id, "text": text[:4000]},
                timeout=20,
            )
        except Exception as e:
            logger.warning("Telegram sendMessage failed: %s", e)

    def _send_photo_url_or_file(
        self,
        chat_id: int | str,
        caption: str,
        photo_path: str | None = None,
        photo_url: str | None = None,
    ) -> None:
        token = self._token
        if not token:
            return
        if photo_path and os.path.isfile(photo_path):
            try:
                boundary = f"----MP3OrgBoundary{int(time.time() * 1000)}"
                mime = mimetypes.guess_type(photo_path)[0] or "image/jpeg"
                with open(photo_path, "rb") as f:
                    file_bytes = f.read()

                body = bytearray()
                for key, val in (("chat_id", str(chat_id)), ("caption", caption[:1000])):
                    body.extend(f"--{boundary}\r\n".encode("utf-8"))
                    body.extend(f'Content-Disposition: form-data; name="{key}"\r\n\r\n'.encode("utf-8"))
                    body.extend(f"{val}\r\n".encode("utf-8"))
                body.extend(f"--{boundary}\r\n".encode("utf-8"))
                fname = os.path.basename(photo_path)
                body.extend(f'Content-Disposition: form-data; name="photo"; filename="{fname}"\r\n'.encode("utf-8"))
                body.extend(f"Content-Type: {mime}\r\n\r\n".encode("utf-8"))
                body.extend(file_bytes)
                body.extend(f"\r\n--{boundary}--\r\n".encode("utf-8"))

                req = urllib.request.Request(
                    f"https://api.telegram.org/bot{token}/sendPhoto",
                    data=bytes(body),
                    headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=30) as resp:
                    resp.read()
                return
            except Exception as e:
                logger.warning("Telegram sendPhoto file upload failed: %s", e)

        if photo_url:
            try:
                self._api_call(
                    "sendPhoto",
                    {"chat_id": chat_id, "photo": photo_url, "caption": caption[:1000]},
                    timeout=20,
                )
                return
            except Exception as e:
                logger.warning("Telegram sendPhoto URL failed: %s", e)

        self._send_message(chat_id, caption)

    def _download_telegram_file(self, file_id: str, target_name: str) -> str:
        res = self._api_call("getFile", {"file_id": file_id}, timeout=20)
        file_path = ((res.get("result") or {}).get("file_path") or "").strip()
        if not file_path:
            raise RuntimeError("لم يتمكن البوت من الوصول إلى الملف على خوادم تيليجرام")
        url = f"https://api.telegram.org/file/bot{self._token}/{file_path}"
        os.makedirs(config.STAGING_DIR, exist_ok=True)
        safe_name = mp3_organizer.sanitize_filename(os.path.splitext(target_name)[0]) + ".mp3"
        dst = os.path.join(config.STAGING_DIR, safe_name)
        if os.path.exists(dst):
            stem, ext = os.path.splitext(safe_name)
            n = 2
            while os.path.exists(os.path.join(config.STAGING_DIR, f"{stem} ({n}){ext}")):
                n += 1
            dst = os.path.join(config.STAGING_DIR, f"{stem} ({n}){ext}")
        with urllib.request.urlopen(url, timeout=120) as resp:
            data = resp.read()
        with open(dst, "wb") as f:
            f.write(data)
        return dst

    # --- Notification hook from ProcessorService ---
    def _on_job_event(self, job: dict[str, Any], review: dict[str, Any] | None = None) -> None:
        if job.get("_is_edit"):
            return
        if not self._token:
            return
        settings = config.get_settings()
        targets: set[str] = set()
        if job.get("telegram_chat_id"):
            targets.add(str(job["telegram_chat_id"]).strip())
        notify_chat = str(settings.get("telegram_notify_chat_id") or "").strip()
        if notify_chat:
            targets.add(notify_chat)
        if not targets:
            return

        status = job.get("status")
        if status == "done":
            caption = (
                f"✅ تم تنظيم الأغنية بنجاح\n"
                f"🎤 الفنان: {job.get('artist') or '-'}\n"
                f"🎵 الأغنية: {job.get('title') or '-'}\n"
                f"📁 الملف: {job.get('final_name') or '-'}"
            )
            photo_tmp = None
            tmp_dir = None
            final_path = job.get("final_path") or ""
            try:
                if final_path and os.path.isfile(final_path) and final_path.lower().endswith(".mp3"):
                    tmp_dir = tempfile.mkdtemp(prefix="tg_cov_")
                    cand = os.path.join(tmp_dir, "cover.jpg")
                    if _extract_embedded_cover(final_path, cand):
                        photo_tmp = cand
                elif final_path and os.path.isdir(final_path):
                    for name in ("cover.jpg", "cover.png"):
                        cand = os.path.join(final_path, name)
                        if os.path.isfile(cand):
                            photo_tmp = cand
                            break
                for cid in targets:
                    self._send_photo_url_or_file(
                        cid,
                        caption,
                        photo_path=photo_tmp,
                        photo_url=job.get("cover_url") or None,
                    )
            finally:
                if tmp_dir and os.path.isdir(tmp_dir):
                    for f in os.listdir(tmp_dir):
                        try:
                            os.remove(os.path.join(tmp_dir, f))
                        except OSError:
                            pass
                    try:
                        os.rmdir(tmp_dir)
                    except OSError:
                        pass
        elif status == "review":
            rid = review["id"] if review else "?"
            msg = (
                f"⚠️ أغنية تحتاج مراجعة (رقم #{rid})\n"
                f"📄 الملف: {job.get('original_name')}\n"
                f"🔍 التخمين: {job.get('artist') or '-'} - {job.get('title') or '-'}\n\n"
                f"يمكنك تعديلها من واجهة الويب أو إرسال:\n"
                f"/fix {rid} اسم الفنان - اسم الأغنية"
            )
            for cid in targets:
                self._send_message(cid, msg)
        elif status == "duplicate":
            msg = (
                f"🔁 أغنية مكررة — نُقلت لمجلد المكرر (أو موجودة مسبقاً)\n"
                f"📄 {job.get('final_name') or job.get('original_name')}\n"
                f"يمكنك حذفها أو استبدال الأصلية من تبويب «المكرر» في الواجهة."
            )
            for cid in targets:
                self._send_message(cid, msg)
        elif status == "failed":
            msg = (
                f"❌ فشلت معالجة: {job.get('original_name')}\n"
                f"السبب: {job.get('error_message') or 'خطأ غير معروف'}"
            )
            for cid in targets:
                self._send_message(cid, msg)

    # --- Message handling ---
    def _is_authorized(self, user_id: int | None, chat_id: int | None) -> bool:
        allowed_raw = config.get_settings().get("telegram_allowed_users", "")
        allowed = config.parse_allowed_telegram_ids(allowed_raw)
        if not allowed:
            return True
        if user_id is not None and int(user_id) in allowed:
            return True
        if chat_id is not None and int(chat_id) in allowed:
            return True
        return False

    def handle_update(self, update: dict[str, Any]) -> None:
        msg = update.get("message") or update.get("edited_message")
        if not isinstance(msg, dict):
            return
        chat = msg.get("chat") or {}
        from_user = msg.get("from") or {}
        chat_id = chat.get("id")
        user_id = from_user.get("id")
        if chat_id is None:
            return

        if not self._is_authorized(user_id, chat_id):
            logger.warning("Unauthorized Telegram access from user_id=%s chat_id=%s", user_id, chat_id)
            self._send_message(chat_id, f"⛔ غير مصرح لك باستخدام هذا البوت.\nمعرّفك (ID): {user_id}")
            return

        text = str(msg.get("text") or "").strip()
        audio = msg.get("audio")
        doc = msg.get("document")

        if audio or (doc and str(doc.get("file_name", "")).lower().endswith(".mp3")):
            file_obj = audio or doc
            file_id = file_obj.get("file_id", "")
            raw_name = file_obj.get("file_name") or f"{file_obj.get('performer', '')} - {file_obj.get('title', '')}".strip(" -") or "telegram_song.mp3"
            self._send_message(chat_id, f"📥 تم استلام الملف: {raw_name}\nجاري التنظيم وجلب البوستر...")
            try:
                local_path = self._download_telegram_file(file_id, raw_name)
                self.processor.enqueue_path(
                    local_path,
                    origin="telegram_file",
                    mode="move",
                    telegram_chat_id=str(chat_id),
                )
            except Exception as e:
                self._send_message(chat_id, f"❌ فشل استلام الملف: {e}")
            return

        if not text:
            return

        low = text.lower()
        if low.startswith("/start") or low.startswith("/help"):
            allowed_note = ""
            if not config.parse_allowed_telegram_ids(config.get_settings().get("telegram_allowed_users", "")):
                allowed_note = f"\n\n🔒 نصيحة أمان: أضف معرّفك `{user_id}` في خانة TELEGRAM_ALLOWED_USERS."
            self._send_message(
                chat_id,
                "🎵 أهلاً بك في بوت Richeh MP3 Organizer!\n\n"
                "• أرسل أي رابط (YouTube وغيرها) لتحويله إلى MP3 وتنظيمه تلقائياً.\n"
                "• أو أرسل ملف MP3 مباشرة.\n\n"
                "الأوامر:\n"
                "/status — حالة التطبيق والمجلدات\n"
                "/fix <id> الفنان - الأغنية — تصحيح أغنية بالمراجعة\n"
                "/update_ytdlp — تحديث محرك التنزيل yt-dlp"
                f"{allowed_note}",
            )
            return

        if low.startswith("/status"):
            stats = self.db.get_stats()
            j = stats["jobs"]
            yt = downloader.get_ytdlp_status()
            self._send_message(
                chat_id,
                f"📊 حالة Richeh MP3 Organizer\n"
                f"✅ مكتمل: {j.get('done', 0)}\n"
                f"⏳ قيد المعالجة: {j.get('processing', 0) + j.get('pending', 0)}\n"
                f"⚠️ للمراجعة: {stats['pending_reviews']}\n"
                f"❌ أخطاء: {j.get('failed', 0)}\n"
                f"📂 مجلدات مراقَبة مفعّلة: {stats['active_watch_folders']}\n"
                f"⬇️ yt-dlp: {yt['version']}",
            )
            return

        if low.startswith("/update_ytdlp"):
            self._send_message(chat_id, "🔄 جاري تحديث yt-dlp، يرجى الانتظار...")
            res = downloader.update_ytdlp()
            if res["ok"]:
                self._send_message(chat_id, f"✅ تم تحديث yt-dlp بنجاح!\nالإصدار السابق: {res['before']}\nالإصدار الحالي: {res['after']}")
            else:
                self._send_message(chat_id, f"❌ فشل تحديث yt-dlp:\n{res['output'][:500]}")
            return

        fix_m = FIX_CMD_RE.match(text)
        if fix_m:
            review_id = int(fix_m.group(1))
            rest = fix_m.group(2).strip()
            if " - " in rest:
                artist, title = [p.strip() for p in rest.split(" - ", 1)]
            else:
                artist, title = "", rest
            self._handle_fix_command(chat_id, review_id, artist, title)
            return

        url_m = URL_RE.search(text)
        if url_m:
            url = url_m.group(0).rstrip(".,);")
            try:
                downloader.validate_url(url)
            except ValueError as e:
                self._send_message(chat_id, f"❌ رابط غير صالح: {e}")
                return
            self._send_message(chat_id, "⏳ جاري تنزيل الأغنية وتحويلها إلى MP3 وتنظيمها...")
            self.processor.enqueue_url_download(
                url,
                origin="telegram_url",
                telegram_chat_id=str(chat_id),
            )
            return

        self._send_message(chat_id, "أرسل رابط أغنية أو ملف MP3، أو استخدم /help لعرض الأوامر.")

    def _handle_fix_command(self, chat_id: int | str, review_id: int, artist: str, title: str) -> None:
        review = self.db.get_review_item(review_id)
        if not review or review["status"] != "pending":
            self._send_message(chat_id, f"❌ لم يتم العثور على مراجعة معلّقة برقم #{review_id}")
            return
        try:
            with open(review["manifest_path"], "r", encoding="utf-8") as f:
                manifest = json.load(f)
            tracks = manifest.get("tracks", [])
            if not tracks:
                self._send_message(chat_id, "❌ ملف المراجعة لا يحتوي على أغاني.")
                return
            first = tracks[0]
            lang = review["lang"] or config.get_settings()["default_lang"]
            best = mp3_organizer.find_best_match(artist, title, float(first.get("duration", 0) or 0), lang)
            cover_url = best["cover_url"] if best else ""
            if not cover_url:
                self._send_message(
                    chat_id,
                    f"⚠️ لم أجد غلافاً تلقائياً لـ «{artist} - {title}». "
                    f"يرجى اختيار غلاف من واجهة الويب (مراجعة #{review_id}).",
                )
                return
            self.processor.apply_review(
                review_id,
                [
                    {
                        "source_file": first["source_file"],
                        "artist": artist or best["artist"],
                        "title": title or best["title"],
                        "cover_url": cover_url,
                    }
                ],
            )
        except Exception as e:
            self._send_message(chat_id, f"❌ تعذر تطبيق المراجعة #{review_id}: {e}")

    # --- Long-polling loop ---
    def _poll_loop(self) -> None:
        logger.info("TelegramBotService polling loop starting")
        try:
            me = self._api_call("getMe", timeout=15)
            with self._lock:
                self._bot_username = ((me.get("result") or {}).get("username") or "").strip()
                self._running = True
                self._last_error = ""
            logger.info("Telegram bot connected as @%s", self._bot_username)
        except Exception as e:
            with self._lock:
                self._running = False
                self._last_error = str(e)
            logger.error("Telegram getMe failed: %s", e)
            return

        while not self._stop_event.is_set():
            try:
                res = self._api_call(
                    "getUpdates",
                    {"offset": self._offset, "timeout": 25, "allowed_updates": ["message", "edited_message"]},
                    timeout=35,
                )
                updates = res.get("result") or []
                for upd in updates:
                    uid = upd.get("update_id")
                    if isinstance(uid, int):
                        self._offset = max(self._offset, uid + 1)
                    try:
                        self.handle_update(upd)
                    except Exception as e:
                        logger.exception("Error handling Telegram update: %s", e)
                with self._lock:
                    self._last_error = ""
            except urllib.error.HTTPError as e:
                with self._lock:
                    self._last_error = f"HTTP {e.code}: {e.reason}"
                logger.warning("Telegram poll HTTP error: %s", e)
                self._stop_event.wait(5)
            except Exception as e:
                with self._lock:
                    self._last_error = str(e)
                logger.warning("Telegram poll error: %s", e)
                self._stop_event.wait(5)

        with self._lock:
            self._running = False
        logger.info("TelegramBotService polling loop stopped")
