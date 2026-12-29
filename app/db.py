"""Thread-safe SQLite state store for watch folders, jobs, processed files, and reviews."""

from __future__ import annotations

import hashlib
import os
import sqlite3
import threading
from datetime import datetime, timezone
from typing import Any

from app import config


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def compute_file_fingerprint(path: str) -> str:
    """Fingerprint based on canonical path, file size, and SHA-256 of first 256 KB."""
    rp = os.path.realpath(path)
    size = os.path.getsize(rp)
    h = hashlib.sha256()
    h.update(f"{rp}|{size}|".encode("utf-8", errors="replace"))
    with open(rp, "rb") as f:
        chunk = f.read(256 * 1024)
        h.update(chunk)
    return h.hexdigest()


class Database:
    def __init__(self, db_path: str | None = None) -> None:
        self.db_path = db_path or config.DB_PATH
        os.makedirs(os.path.dirname(os.path.abspath(self.db_path)), exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False, timeout=30.0)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA foreign_keys=ON;")
            self._init_schema()
            self._seed_defaults()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _init_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS watch_folders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                path TEXT NOT NULL UNIQUE,
                mode TEXT NOT NULL DEFAULT 'move' CHECK (mode IN ('move', 'in_place')),
                output_dir TEXT NOT NULL,
                review_dir TEXT NOT NULL,
                recursive INTEGER NOT NULL DEFAULT 1,
                lang TEXT NOT NULL DEFAULT 'smart-ar',
                save_covers INTEGER NOT NULL DEFAULT 1,
                enabled INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_path TEXT NOT NULL,
                watch_folder_id INTEGER,
                origin TEXT NOT NULL DEFAULT 'watch',
                item_type TEXT NOT NULL DEFAULT 'file',
                status TEXT NOT NULL DEFAULT 'pending',
                original_name TEXT NOT NULL,
                final_name TEXT DEFAULT '',
                final_path TEXT DEFAULT '',
                review_path TEXT DEFAULT '',
                artist TEXT DEFAULT '',
                title TEXT DEFAULT '',
                album TEXT DEFAULT '',
                cover_url TEXT DEFAULT '',
                confidence TEXT DEFAULT '',
                score REAL DEFAULT 0.0,
                error_message TEXT DEFAULT '',
                telegram_chat_id TEXT DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY (watch_folder_id) REFERENCES watch_folders(id) ON DELETE SET NULL
            );

            CREATE TABLE IF NOT EXISTS processed_files (
                fingerprint TEXT PRIMARY KEY,
                file_path TEXT NOT NULL,
                job_id INTEGER,
                processed_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS review_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id INTEGER NOT NULL,
                target_path TEXT NOT NULL,
                manifest_path TEXT NOT NULL,
                output_dir TEXT NOT NULL,
                mode TEXT NOT NULL DEFAULT 'move',
                lang TEXT NOT NULL DEFAULT 'smart-ar',
                save_covers INTEGER NOT NULL DEFAULT 1,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY (job_id) REFERENCES jobs(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS duplicate_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id INTEGER NOT NULL,
                duplicate_path TEXT NOT NULL,
                duplicate_cover_path TEXT DEFAULT '',
                existing_path TEXT NOT NULL,
                existing_job_id INTEGER,
                output_dir TEXT NOT NULL,
                artist TEXT DEFAULT '',
                title TEXT DEFAULT '',
                reason TEXT DEFAULT '',
                dup_duration REAL DEFAULT 0.0,
                dup_size INTEGER DEFAULT 0,
                dup_bitrate INTEGER DEFAULT 0,
                existing_duration REAL DEFAULT 0.0,
                existing_size INTEGER DEFAULT 0,
                existing_bitrate INTEGER DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY (job_id) REFERENCES jobs(id) ON DELETE CASCADE
            );

            CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status);
            CREATE INDEX IF NOT EXISTS idx_jobs_created ON jobs(created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_reviews_status ON review_items(status);
            CREATE INDEX IF NOT EXISTS idx_duplicates_status ON duplicate_items(status);
            """
        )
        self._conn.commit()

    def _seed_defaults(self) -> None:
        cur = self._conn.execute("SELECT COUNT(*) FROM watch_folders")
        if cur.fetchone()[0] > 0:
            return
        settings = config.get_settings()
        now = _now_iso()
        self._conn.execute(
            """
            INSERT INTO watch_folders
                (name, path, mode, output_dir, review_dir, recursive, lang, save_covers, enabled, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "الوارد الرئيسي",
                config.DEFAULT_INBOX_DIR,
                "move",
                config.DEFAULT_DONE_DIR,
                config.DEFAULT_REVIEW_DIR,
                1,
                settings["default_lang"],
                1 if settings["save_covers"] else 0,
                1,
                now,
            ),
        )
        for idx, extra in enumerate(config.get_extra_watch_dirs(), 1):
            if extra == config.DEFAULT_INBOX_DIR:
                continue
            name = os.path.basename(extra) or f"مجلد مراقب {idx}"
            self._conn.execute(
                """
                INSERT OR IGNORE INTO watch_folders
                    (name, path, mode, output_dir, review_dir, recursive, lang, save_covers, enabled, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    name,
                    extra,
                    "move",
                    config.DEFAULT_DONE_DIR,
                    config.DEFAULT_REVIEW_DIR,
                    1,
                    settings["default_lang"],
                    1 if settings["save_covers"] else 0,
                    1,
                    now,
                ),
            )
        self._conn.commit()

    @staticmethod
    def _row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        return dict(row)

    # --- Watch Folders ---
    def list_watch_folders(self, enabled_only: bool = False) -> list[dict[str, Any]]:
        sql = "SELECT * FROM watch_folders"
        if enabled_only:
            sql += " WHERE enabled = 1"
        sql += " ORDER BY id ASC"
        with self._lock:
            rows = self._conn.execute(sql).fetchall()
            return [dict(r) for r in rows]

    def get_watch_folder(self, folder_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM watch_folders WHERE id = ?", (folder_id,)).fetchone()
            return self._row_to_dict(row)

    def create_watch_folder(self, data: dict[str, Any]) -> dict[str, Any]:
        now = _now_iso()
        mode = data.get("mode", "move")
        if mode not in ("move", "in_place"):
            raise ValueError("mode must be 'move' or 'in_place'")
        path = os.path.abspath(str(data["path"]).strip())
        output_dir = os.path.abspath(str(data.get("output_dir") or config.DEFAULT_DONE_DIR).strip())
        review_dir = os.path.abspath(str(data.get("review_dir") or config.DEFAULT_REVIEW_DIR).strip())
        lang = str(data.get("lang") or config.get_settings()["default_lang"]).strip()
        if lang not in config.VALID_LANGS:
            lang = "smart-ar"
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO watch_folders
                    (name, path, mode, output_dir, review_dir, recursive, lang, save_covers, enabled, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(data.get("name") or os.path.basename(path) or path).strip(),
                    path,
                    mode,
                    output_dir,
                    review_dir,
                    1 if data.get("recursive", True) else 0,
                    lang,
                    1 if data.get("save_covers", True) else 0,
                    1 if data.get("enabled", True) else 0,
                    now,
                ),
            )
            self._conn.commit()
            return self.get_watch_folder(int(cur.lastrowid))  # type: ignore[return-value]

    def update_watch_folder(self, folder_id: int, patch: dict[str, Any]) -> dict[str, Any] | None:
        existing = self.get_watch_folder(folder_id)
        if not existing:
            return None
        fields: dict[str, Any] = {}
        if "name" in patch and patch["name"] is not None:
            fields["name"] = str(patch["name"]).strip()
        if "path" in patch and patch["path"] is not None:
            fields["path"] = os.path.abspath(str(patch["path"]).strip())
        if "mode" in patch and patch["mode"] in ("move", "in_place"):
            fields["mode"] = patch["mode"]
        if "output_dir" in patch and patch["output_dir"] is not None:
            fields["output_dir"] = os.path.abspath(str(patch["output_dir"]).strip())
        if "review_dir" in patch and patch["review_dir"] is not None:
            fields["review_dir"] = os.path.abspath(str(patch["review_dir"]).strip())
        if "recursive" in patch:
            fields["recursive"] = 1 if patch["recursive"] else 0
        if "lang" in patch and str(patch["lang"]).strip() in config.VALID_LANGS:
            fields["lang"] = str(patch["lang"]).strip()
        if "save_covers" in patch:
            fields["save_covers"] = 1 if patch["save_covers"] else 0
        if "enabled" in patch:
            fields["enabled"] = 1 if patch["enabled"] else 0
        if not fields:
            return existing
        set_clause = ", ".join(f"{k} = ?" for k in fields)
        values = list(fields.values()) + [folder_id]
        with self._lock:
            self._conn.execute(f"UPDATE watch_folders SET {set_clause} WHERE id = ?", values)
            self._conn.commit()
            return self.get_watch_folder(folder_id)

    def delete_watch_folder(self, folder_id: int) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM watch_folders WHERE id = ?", (folder_id,))
            self._conn.commit()
            return cur.rowcount > 0

    # --- Jobs ---
    def create_job(
        self,
        *,
        source_path: str,
        original_name: str,
        watch_folder_id: int | None = None,
        origin: str = "watch",
        item_type: str = "file",
        status: str = "pending",
        telegram_chat_id: str = "",
    ) -> dict[str, Any]:
        now = _now_iso()
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO jobs
                    (source_path, watch_folder_id, origin, item_type, status, original_name,
                     telegram_chat_id, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    source_path,
                    watch_folder_id,
                    origin,
                    item_type,
                    status,
                    original_name,
                    str(telegram_chat_id or ""),
                    now,
                    now,
                ),
            )
            self._conn.commit()
            return self.get_job(int(cur.lastrowid))  # type: ignore[return-value]

    def get_job(self, job_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            return self._row_to_dict(row)

    def update_job(self, job_id: int, **fields: Any) -> dict[str, Any] | None:
        allowed = {
            "source_path",
            "item_type",
            "status",
            "final_name",
            "final_path",
            "review_path",
            "artist",
            "title",
            "album",
            "cover_url",
            "confidence",
            "score",
            "error_message",
        }
        filtered = {k: v for k, v in fields.items() if k in allowed}
        filtered["updated_at"] = _now_iso()
        set_clause = ", ".join(f"{k} = ?" for k in filtered)
        values = list(filtered.values()) + [job_id]
        with self._lock:
            self._conn.execute(f"UPDATE jobs SET {set_clause} WHERE id = ?", values)
            self._conn.commit()
            return self.get_job(job_id)

    def list_jobs(self, status: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        limit = max(1, min(500, int(limit)))
        statuses: list[str] = []
        if status:
            raw = status.strip()
            if raw == "active":
                statuses = ["processing", "pending"]
            else:
                statuses = [s.strip() for s in raw.split(",") if s.strip()]
        with self._lock:
            if len(statuses) == 1:
                rows = self._conn.execute(
                    "SELECT * FROM jobs WHERE status = ? ORDER BY id DESC LIMIT ?",
                    (statuses[0], limit),
                ).fetchall()
            elif len(statuses) > 1:
                placeholders = ",".join("?" for _ in statuses)
                rows = self._conn.execute(
                    f"SELECT * FROM jobs WHERE status IN ({placeholders}) ORDER BY id DESC LIMIT ?",
                    (*statuses, limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM jobs ORDER BY id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            return [dict(r) for r in rows]

    def get_stats(self) -> dict[str, Any]:
        with self._lock:
            counts: dict[str, int] = {
                "pending": 0,
                "processing": 0,
                "done": 0,
                "review": 0,
                "duplicate": 0,
                "failed": 0,
                "skipped": 0,
            }
            for row in self._conn.execute("SELECT status, COUNT(*) AS cnt FROM jobs GROUP BY status"):
                counts[row["status"]] = int(row["cnt"])
            pending_reviews = int(
                self._conn.execute("SELECT COUNT(*) FROM review_items WHERE status = 'pending'").fetchone()[0]
            )
            pending_duplicates = int(
                self._conn.execute("SELECT COUNT(*) FROM duplicate_items WHERE status = 'pending'").fetchone()[0]
            )
            active_folders = int(
                self._conn.execute("SELECT COUNT(*) FROM watch_folders WHERE enabled = 1").fetchone()[0]
            )
            return {
                "jobs": counts,
                "total_jobs": sum(counts.values()),
                "pending_reviews": pending_reviews,
                "pending_duplicates": pending_duplicates,
                "active_watch_folders": active_folders,
            }

    # --- Processed files (in-place deduplication) ---
    def is_fingerprint_processed(self, fingerprint: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM processed_files WHERE fingerprint = ?",
                (fingerprint,),
            ).fetchone()
            return row is not None

    def mark_file_processed(self, file_path: str, job_id: int | None = None) -> str:
        fp = compute_file_fingerprint(file_path)
        with self._lock:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO processed_files (fingerprint, file_path, job_id, processed_at)
                VALUES (?, ?, ?, ?)
                """,
                (fp, os.path.realpath(file_path), job_id, _now_iso()),
            )
            self._conn.commit()
        return fp

    # --- Review items ---
    def create_review_item(
        self,
        *,
        job_id: int,
        target_path: str,
        manifest_path: str,
        output_dir: str,
        mode: str = "move",
        lang: str = "smart-ar",
        save_covers: bool = True,
    ) -> dict[str, Any]:
        now = _now_iso()
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO review_items
                    (job_id, target_path, manifest_path, output_dir, mode, lang, save_covers, status, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)
                """,
                (
                    job_id,
                    target_path,
                    manifest_path,
                    output_dir,
                    mode,
                    lang,
                    1 if save_covers else 0,
                    now,
                    now,
                ),
            )
            self._conn.commit()
            return self.get_review_item(int(cur.lastrowid))  # type: ignore[return-value]

    def get_review_item(self, review_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT r.*, j.original_name, j.origin, j.telegram_chat_id, j.item_type
                FROM review_items r
                JOIN jobs j ON j.id = r.job_id
                WHERE r.id = ?
                """,
                (review_id,),
            ).fetchone()
            return self._row_to_dict(row)

    def list_review_items(self, status: str | None = "pending") -> list[dict[str, Any]]:
        with self._lock:
            if status:
                rows = self._conn.execute(
                    """
                    SELECT r.*, j.original_name, j.origin, j.telegram_chat_id, j.item_type
                    FROM review_items r
                    JOIN jobs j ON j.id = r.job_id
                    WHERE r.status = ?
                    ORDER BY r.id DESC
                    """,
                    (status,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT r.*, j.original_name, j.origin, j.telegram_chat_id, j.item_type
                    FROM review_items r
                    JOIN jobs j ON j.id = r.job_id
                    ORDER BY r.id DESC
                    """
                ).fetchall()
            return [dict(r) for r in rows]

    def update_review_status(self, review_id: int, status: str) -> dict[str, Any] | None:
        with self._lock:
            self._conn.execute(
                "UPDATE review_items SET status = ?, updated_at = ? WHERE id = ?",
                (status, _now_iso(), review_id),
            )
            self._conn.commit()
            return self.get_review_item(review_id)

    # --- Duplicate lookup helpers ---
    def find_completed_job_by_url_or_vid(self, url: str, yt_vid: str = "") -> dict[str, Any] | None:
        clean_url = (url or "").strip()
        clean_vid = (yt_vid or "").strip()
        with self._lock:
            if clean_vid:
                rows = self._conn.execute(
                    """
                    SELECT * FROM jobs
                    WHERE status = 'done' AND final_path != ''
                      AND (original_name = ? OR original_name LIKE ?)
                    ORDER BY id DESC
                    LIMIT 15
                    """,
                    (clean_url, f"%{clean_vid}%"),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT * FROM jobs
                    WHERE status = 'done' AND final_path != '' AND original_name = ?
                    ORDER BY id DESC
                    LIMIT 15
                    """,
                    (clean_url,),
                ).fetchall()
            for r in rows:
                d = dict(r)
                if d.get("final_path") and os.path.isfile(d["final_path"]):
                    return d
            return None

    def find_done_job_by_final_path(self, final_path: str) -> dict[str, Any] | None:
        rp = os.path.realpath(final_path)
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM jobs WHERE status = 'done' AND final_path != '' ORDER BY id DESC"
            ).fetchall()
            for r in rows:
                d = dict(r)
                if d.get("final_path") and os.path.realpath(d["final_path"]) == rp:
                    return d
            return None

    # --- Duplicate items ---
    def create_duplicate_item(
        self,
        *,
        job_id: int,
        duplicate_path: str,
        duplicate_cover_path: str = "",
        existing_path: str,
        existing_job_id: int | None = None,
        output_dir: str,
        artist: str = "",
        title: str = "",
        reason: str = "",
        dup_duration: float = 0.0,
        dup_size: int = 0,
        dup_bitrate: int = 0,
        existing_duration: float = 0.0,
        existing_size: int = 0,
        existing_bitrate: int = 0,
    ) -> dict[str, Any]:
        now = _now_iso()
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO duplicate_items
                    (job_id, duplicate_path, duplicate_cover_path, existing_path, existing_job_id,
                     output_dir, artist, title, reason,
                     dup_duration, dup_size, dup_bitrate,
                     existing_duration, existing_size, existing_bitrate,
                     status, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)
                """,
                (
                    job_id,
                    duplicate_path,
                    duplicate_cover_path,
                    existing_path,
                    existing_job_id,
                    output_dir,
                    artist,
                    title,
                    reason,
                    dup_duration,
                    dup_size,
                    dup_bitrate,
                    existing_duration,
                    existing_size,
                    existing_bitrate,
                    now,
                    now,
                ),
            )
            self._conn.commit()
            return self.get_duplicate_item(int(cur.lastrowid))  # type: ignore[return-value]

    def get_duplicate_item(self, dup_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT d.*, j.original_name, j.origin, j.telegram_chat_id, j.cover_url
                FROM duplicate_items d
                JOIN jobs j ON j.id = d.job_id
                WHERE d.id = ?
                """,
                (dup_id,),
            ).fetchone()
            return self._row_to_dict(row)

    def list_duplicate_items(self, status: str | None = "pending") -> list[dict[str, Any]]:
        with self._lock:
            if status:
                rows = self._conn.execute(
                    """
                    SELECT d.*, j.original_name, j.origin, j.telegram_chat_id, j.cover_url
                    FROM duplicate_items d
                    JOIN jobs j ON j.id = d.job_id
                    WHERE d.status = ?
                    ORDER BY d.id DESC
                    """,
                    (status,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT d.*, j.original_name, j.origin, j.telegram_chat_id, j.cover_url
                    FROM duplicate_items d
                    JOIN jobs j ON j.id = d.job_id
                    ORDER BY d.id DESC
                    """
                ).fetchall()
            return [dict(r) for r in rows]

    def update_duplicate_status(self, dup_id: int, status: str) -> dict[str, Any] | None:
        with self._lock:
            self._conn.execute(
                "UPDATE duplicate_items SET status = ?, updated_at = ? WHERE id = ?",
                (status, _now_iso(), dup_id),
            )
            self._conn.commit()
            return self.get_duplicate_item(dup_id)
