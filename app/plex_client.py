"""Optional Plex Media Server API client with debounced automatic music library refresh."""

from __future__ import annotations

import json
import logging
import threading
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from typing import Any

from app import config

logger = logging.getLogger(__name__)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def normalize_plex_url(url: str) -> str:
    raw = (url or "").strip().rstrip("/")
    if not raw:
        raise ValueError("عنوان سيرفر Plex فارغ")
    if not raw.startswith(("http://", "https://")):
        raw = "http://" + raw
    parsed = urllib.parse.urlparse(raw)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        raise ValueError("عنوان سيرفر Plex غير صالح")
    return f"{parsed.scheme}://{parsed.netloc}{parsed.path}".rstrip("/")


def list_sections(plex_url: str, token: str, timeout: int = 10) -> list[dict[str, Any]]:
    base = normalize_plex_url(plex_url)
    clean_token = (token or "").strip()
    if not clean_token:
        raise ValueError("يرجى إدخال X-Plex-Token")

    url = f"{base}/library/sections"
    req = urllib.request.Request(
        url,
        headers={
            "X-Plex-Token": clean_token,
            "Accept": "application/json",
        },
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")

    sections: list[dict[str, Any]] = []
    stripped = raw.lstrip()
    if stripped.startswith("{"):
        data = json.loads(raw)
        dirs = (data.get("MediaContainer") or {}).get("Directory") or []
        for d in dirs:
            locs = [str(loc.get("path", "")).strip() for loc in (d.get("Location") or []) if loc.get("path")]
            sections.append(
                {
                    "id": str(d.get("key", "")).strip(),
                    "title": str(d.get("title", "")).strip(),
                    "type": str(d.get("type", "")).strip(),
                    "locations": locs,
                }
            )
    else:
        root = ET.fromstring(raw)
        for elem in root.findall(".//Directory"):
            locs = [str(loc.attrib.get("path", "")).strip() for loc in elem.findall("Location") if loc.attrib.get("path")]
            sections.append(
                {
                    "id": str(elem.attrib.get("key", "")).strip(),
                    "title": str(elem.attrib.get("title", "")).strip(),
                    "type": str(elem.attrib.get("type", "")).strip(),
                    "locations": locs,
                }
            )

    sections.sort(key=lambda s: (0 if s["type"] == "artist" else 1, s["title"].lower()))
    return sections


def refresh_item_by_query(
    plex_url: str,
    token: str,
    section_id: str,
    query: str,
    timeout: int = 8,
) -> int:
    """Best-effort metadata refresh for matching track(s) and their album(s) in Plex."""
    clean_query = (query or "").strip()
    if not clean_query:
        return 0
    try:
        base = normalize_plex_url(plex_url)
    except ValueError:
        return 0
    clean_token = (token or "").strip()
    clean_section = str(section_id or "").strip()
    if not clean_token or not clean_section:
        return 0

    search_url = (
        f"{base}/library/sections/{urllib.parse.quote(clean_section, safe='')}/search?"
        + urllib.parse.urlencode({"type": "10", "query": clean_query})
    )
    req = urllib.request.Request(
        search_url,
        headers={"X-Plex-Token": clean_token, "Accept": "application/json"},
        method="GET",
    )
    refreshed = 0
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        items = (data.get("MediaContainer") or {}).get("Metadata") or []
        keys_to_refresh: list[str] = []
        for item in items[:3]:
            rk = str(item.get("ratingKey") or "").strip()
            pk = str(item.get("parentRatingKey") or "").strip()
            if rk and rk not in keys_to_refresh:
                keys_to_refresh.append(rk)
            if pk and pk not in keys_to_refresh:
                keys_to_refresh.append(pk)
        for key in keys_to_refresh:
            try:
                rurl = f"{base}/library/metadata/{urllib.parse.quote(key, safe='')}/refresh"
                rreq = urllib.request.Request(rurl, headers={"X-Plex-Token": clean_token}, method="PUT")
                with urllib.request.urlopen(rreq, timeout=timeout) as rresp:
                    if getattr(rresp, "status", 200) in (200, 204):
                        refreshed += 1
            except Exception:
                continue
    except Exception as e:
        logger.debug("Plex item refresh lookup skipped for '%s': %s", clean_query, e)
    return refreshed


def refresh_section(
    plex_url: str,
    token: str,
    section_id: str,
    scan_path: str = "",
    force: bool = False,
    timeout: int = 10,
) -> tuple[bool, str]:
    try:
        base = normalize_plex_url(plex_url)
    except ValueError as e:
        return False, str(e)

    clean_token = (token or "").strip()
    clean_section = str(section_id or "").strip()
    if not clean_token:
        return False, "يرجى إدخال X-Plex-Token"
    if not clean_section:
        return False, "يرجى اختيار مكتبة Plex أولاً"

    sec_q = urllib.parse.quote(clean_section, safe="")
    clean_path = (scan_path or "").strip()

    try:
        if force:
            # First scan the folder path (if configured) so renamed files are picked up immediately
            if clean_path:
                path_url = f"{base}/library/sections/{sec_q}/refresh?" + urllib.parse.urlencode({"path": clean_path})
                req_path = urllib.request.Request(path_url, headers={"X-Plex-Token": clean_token}, method="GET")
                with urllib.request.urlopen(req_path, timeout=timeout):
                    pass

            # Separate force=1 call without path= so Plex re-reads embedded ID3 tags & updated cover art
            force_url = f"{base}/library/sections/{sec_q}/refresh?force=1"
            req_force = urllib.request.Request(force_url, headers={"X-Plex-Token": clean_token}, method="GET")
            with urllib.request.urlopen(req_force, timeout=timeout) as resp:
                status = getattr(resp, "status", 200)
                if status in (200, 204):
                    return True, f"تم إجبار تحديث بيانات وأغلفة مكتبة Plex رقم {clean_section}"
                return False, f"استجابة غير متوقعة من Plex: HTTP {status}"

        url = f"{base}/library/sections/{sec_q}/refresh"
        if clean_path:
            url += "?" + urllib.parse.urlencode({"path": clean_path})
        req = urllib.request.Request(url, headers={"X-Plex-Token": clean_token}, method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            if status in (200, 204):
                scope = f" (المسار: {clean_path})" if clean_path else ""
                return True, f"تم إرسال طلب تحديث مكتبة Plex رقم {clean_section}{scope}"
            return False, f"استجابة غير متوقعة من Plex: HTTP {status}"
    except urllib.error.HTTPError as e:
        if e.code == 401:
            return False, "رفض Plex التوكن (HTTP 401) — تأكد من صحة X-Plex-Token"
        if e.code == 404:
            return False, f"المكتبة رقم {clean_section} غير موجودة في Plex (HTTP 404)"
        return False, f"خطأ HTTP {e.code} من Plex: {e.reason}"
    except Exception as e:
        return False, f"فشل الاتصال بسيرفر Plex: {e}"


def test_connection(plex_url: str, token: str) -> dict[str, Any]:
    try:
        sections = list_sections(plex_url, token)
    except urllib.error.HTTPError as e:
        if e.code == 401:
            msg = "رفض Plex التوكن (HTTP 401) — تأكد من صحة X-Plex-Token"
        else:
            msg = f"خطأ HTTP {e.code} من Plex: {e.reason}"
        return {"ok": False, "message": msg, "sections": [], "suggested_section_id": ""}
    except Exception as e:
        return {"ok": False, "message": f"فشل الاتصال بسيرفر Plex: {e}", "sections": [], "suggested_section_id": ""}

    suggested = next((s["id"] for s in sections if s["type"] == "artist"), sections[0]["id"] if sections else "")
    return {
        "ok": True,
        "message": f"الاتصال ناجح — تم العثور على {len(sections)} مكتبة",
        "sections": sections,
        "suggested_section_id": suggested,
    }


class PlexNotifier:
    """Listens to completed jobs and triggers a debounced Plex library refresh."""

    def __init__(self, processor: Any, debounce_seconds: float = 3.0) -> None:
        self.processor = processor
        self.debounce_seconds = debounce_seconds
        self._lock = threading.RLock()
        self._timer: threading.Timer | None = None
        self._pending_force: bool = False
        self._pending_query: str = ""
        self._last_refresh_at: str = ""
        self._last_refresh_ok: bool | None = None
        self._last_error: str = ""
        self.processor.add_notify_callback(self._on_job_event)

    def stop(self) -> None:
        with self._lock:
            if self._timer:
                self._timer.cancel()
                self._timer = None

    def status(self) -> dict[str, Any]:
        s = config.get_settings(masked=False)
        configured = bool(s.get("plex_url") and s.get("plex_token") and s.get("plex_section_id"))
        enabled = bool(s.get("plex_enabled") and configured)
        with self._lock:
            return {
                "configured": configured,
                "enabled": enabled,
                "section_id": s.get("plex_section_id", ""),
                "last_refresh_at": self._last_refresh_at,
                "last_refresh_ok": self._last_refresh_ok,
                "last_error": self._last_error,
            }

    def _on_job_event(self, job: dict[str, Any], review: dict[str, Any] | None = None) -> None:
        if job.get("status") != "done":
            return
        s = config.get_settings(masked=False)
        if not s.get("plex_enabled"):
            return
        if not (s.get("plex_url") and s.get("plex_token") and s.get("plex_section_id")):
            return
        is_edit = bool(job.get("_is_edit"))
        query = (job.get("title") or job.get("final_name") or "").strip() if is_edit else ""
        self._schedule_refresh(force=is_edit, query=query)

    def _schedule_refresh(self, force: bool = False, query: str = "") -> None:
        with self._lock:
            self._pending_force = self._pending_force or bool(force)
            if query:
                self._pending_query = query
            if self._timer:
                self._timer.cancel()
            self._timer = threading.Timer(self.debounce_seconds, self._run_scheduled_refresh)
            self._timer.daemon = True
            self._timer.start()

    def _run_scheduled_refresh(self) -> None:
        with self._lock:
            self._timer = None
            force = self._pending_force
            query = self._pending_query
            self._pending_force = False
            self._pending_query = ""
        ok, msg = self.trigger_now(force=force, query=query)
        if ok:
            logger.info("Plex auto-refresh triggered (force=%s): %s", force, msg)
        else:
            logger.warning("Plex auto-refresh failed (force=%s): %s", force, msg)

    def trigger_now(
        self,
        plex_url: str | None = None,
        token: str | None = None,
        section_id: str | None = None,
        scan_path: str | None = None,
        force: bool = False,
        query: str = "",
    ) -> tuple[bool, str]:
        s = config.get_settings(masked=False)
        url = (plex_url or s.get("plex_url") or "").strip()
        tok = (token or "").strip()
        if not tok or "••••" in tok:
            tok = (s.get("plex_token") or "").strip()
        sec = str(section_id if section_id is not None else s.get("plex_section_id") or "").strip()
        sp = str(scan_path if scan_path is not None else s.get("plex_scan_path") or "").strip()

        ok, msg = refresh_section(url, tok, sec, scan_path=sp, force=force)
        if ok and force and query:
            refresh_item_by_query(url, tok, sec, query)
        with self._lock:
            self._last_refresh_at = _now_iso()
            self._last_refresh_ok = ok
            self._last_error = "" if ok else msg
        return ok, msg
