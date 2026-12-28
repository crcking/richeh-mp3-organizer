"""Multi-folder polling watcher with SMB-safe stability debouncing and recursive album support."""

from __future__ import annotations

import logging
import os
import threading
import time
from typing import Any

from app import config
from app.db import Database, compute_file_fingerprint
from app.processor import ProcessorService

logger = logging.getLogger(__name__)

IGNORE_SUFFIXES = (".part", ".tmp", ".crdownload", ".partial", ".ytdl")
IGNORE_DIRS = {"covers", "_staging", "__pycache__"}


def _is_ignored_name(name: str) -> bool:
    if not name or name.startswith(".") or name.startswith("._"):
        return True
    low = name.lower()
    return low.endswith(IGNORE_SUFFIXES)


def _snapshot_file(path: str) -> tuple[int, float, int]:
    st = os.stat(path)
    return (st.st_size, st.st_mtime, 1)


def _snapshot_dir(path: str) -> tuple[int, float, int] | None:
    total_size = 0
    max_mtime = 0.0
    mp3_count = 0
    try:
        for entry in os.scandir(path):
            if _is_ignored_name(entry.name):
                continue
            if entry.is_file(follow_symlinks=False) and entry.name.lower().endswith(".mp3"):
                st = entry.stat(follow_symlinks=False)
                total_size += st.st_size
                max_mtime = max(max_mtime, st.st_mtime)
                mp3_count += 1
    except OSError:
        return None
    if mp3_count == 0:
        return None
    return (total_size, max_mtime, mp3_count)


class FolderWatcher:
    def __init__(self, db: Database, processor: ProcessorService) -> None:
        self.db = db
        self.processor = processor
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._thread: threading.Thread | None = None
        # path -> (snapshot_tuple, first_seen_monotonic)
        self._stability: dict[str, tuple[tuple[int, float, int], float]] = {}

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run_loop, name="folder-watcher", daemon=True)
        self._thread.start()
        logger.info("FolderWatcher started")

    def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        if self._thread:
            self._thread.join(timeout=10)
        logger.info("FolderWatcher stopped")

    def trigger_scan_now(self) -> None:
        self._wake_event.set()

    def _reserved_dirs(self, folders: list[dict[str, Any]]) -> tuple[set[str], set[tuple[int, int]]]:
        reserved_paths: set[str] = {
            os.path.realpath(config.PROCESSING_DIR),
            os.path.realpath(config.STAGING_DIR),
            os.path.realpath(config.DEFAULT_DONE_DIR),
            os.path.realpath(config.DEFAULT_REVIEW_DIR),
            os.path.realpath(config.DEFAULT_DUPLICATES_DIR),
        }
        for wf in folders:
            # Never recursively treat a move-mode output/review folder as an inbox item
            if wf["mode"] == "move":
                out_real = os.path.realpath(wf["output_dir"])
                rev_real = os.path.realpath(wf["review_dir"])
                wf_real = os.path.realpath(wf["path"])
                if out_real != wf_real:
                    reserved_paths.add(out_real)
                if rev_real != wf_real:
                    reserved_paths.add(rev_real)

        reserved_inodes: set[tuple[int, int]] = set()
        for rp in reserved_paths:
            try:
                st = os.stat(rp)
                reserved_inodes.add((st.st_dev, st.st_ino))
            except OSError:
                pass
        return reserved_paths, reserved_inodes

    def _is_under_reserved(
        self,
        path: str,
        reserved_paths: set[str],
        reserved_inodes: set[tuple[int, int]],
    ) -> bool:
        rp = os.path.realpath(path)
        for r in reserved_paths:
            if rp == r or rp.startswith(r + os.sep):
                return True
        if reserved_inodes:
            try:
                st = os.stat(rp)
                if (st.st_dev, st.st_ino) in reserved_inodes:
                    return True
            except OSError:
                pass
        return False

    def _discover_items(
        self,
        wf: dict[str, Any],
        reserved_paths: set[str],
        reserved_inodes: set[tuple[int, int]],
    ) -> list[tuple[str, tuple[int, float, int]]]:
        root = wf["path"]
        if not os.path.isdir(root):
            return []
        recursive = bool(wf["recursive"])
        mode = wf["mode"]
        found: list[tuple[str, tuple[int, float, int]]] = []

        def scan_dir(current: str, depth: int) -> None:
            try:
                entries = list(os.scandir(current))
            except OSError:
                return

            has_mp3_here = False
            subdirs: list[str] = []
            files: list[str] = []

            for entry in entries:
                name = entry.name
                if _is_ignored_name(name):
                    continue
                try:
                    if entry.is_dir(follow_symlinks=False):
                        if name.lower() in IGNORE_DIRS:
                            continue
                        if self._is_under_reserved(entry.path, reserved_paths, reserved_inodes):
                            continue
                        subdirs.append(entry.path)
                    elif entry.is_file(follow_symlinks=False) and name.lower().endswith(".mp3"):
                        has_mp3_here = True
                        files.append(entry.path)
                except OSError:
                    continue

            if depth == 0:
                # Top-level MP3 files are always processed individually
                for fp in files:
                    try:
                        snap = _snapshot_file(fp)
                        if snap[0] > 0:
                            found.append((fp, snap))
                    except OSError:
                        pass
                if recursive:
                    for sd in subdirs:
                        scan_dir(sd, depth + 1)
            else:
                if has_mp3_here and not subdirs:
                    # Leaf album directory
                    if mode == "move":
                        snap = _snapshot_dir(current)
                        if snap and snap[0] > 0:
                            found.append((current, snap))
                    else:
                        # In-place: queue each unprocessed MP3 individually so already-done files aren't touched
                        for fp in files:
                            try:
                                snap = _snapshot_file(fp)
                                if snap[0] > 0:
                                    found.append((fp, snap))
                            except OSError:
                                pass
                else:
                    # Mixed folder containing both MP3s and sub-albums: treat MP3s individually and descend
                    for fp in files:
                        try:
                            snap = _snapshot_file(fp)
                            if snap[0] > 0:
                                found.append((fp, snap))
                        except OSError:
                            pass
                    if recursive:
                        for sd in subdirs:
                            scan_dir(sd, depth + 1)

        scan_dir(root, 0)
        return found

    def scan_once(self) -> int:
        settings = config.get_settings()
        stability_secs = float(settings["file_stability_seconds"])
        now_mono = time.monotonic()

        folders = self.db.list_watch_folders(enabled_only=True)
        reserved_paths, reserved_inodes = self._reserved_dirs(folders)
        seen_paths: set[str] = set()
        enqueued = 0

        for wf in folders:
            items = self._discover_items(wf, reserved_paths, reserved_inodes)
            for item_path, snap in items:
                rp = os.path.realpath(item_path)
                seen_paths.add(rp)

                if self.processor.is_path_inflight(item_path):
                    continue

                # Skip already processed in-place files quickly before waiting on stability
                if wf["mode"] == "in_place" and os.path.isfile(item_path):
                    try:
                        fp = compute_file_fingerprint(item_path)
                        if self.db.is_fingerprint_processed(fp):
                            continue
                    except OSError:
                        continue

                prev = self._stability.get(rp)
                if prev is None or prev[0] != snap:
                    self._stability[rp] = (snap, now_mono)
                    continue

                if (now_mono - prev[1]) >= stability_secs:
                    # Stable long enough — enqueue!
                    self._stability.pop(rp, None)
                    job = self.processor.enqueue_path(
                        item_path,
                        watch_folder=wf,
                        origin="watch",
                    )
                    if job:
                        enqueued += 1
                        logger.info("Watcher enqueued job #%s (%s): %s", job["id"], wf["name"], item_path)

        # Prune stale stability entries for deleted/moved files
        stale = [k for k in self._stability if k not in seen_paths]
        for k in stale:
            self._stability.pop(k, None)

        return enqueued

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.scan_once()
            except Exception as e:
                logger.exception("Error during watch scan: %s", e)
            interval = float(config.get_settings()["watch_poll_interval"])
            self._wake_event.wait(timeout=interval)
            self._wake_event.clear()
