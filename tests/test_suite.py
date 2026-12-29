"""Comprehensive local test suite for MP3 Organizer smart Docker app."""

from __future__ import annotations

import functools
import http.server
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest import mock

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))


def _make_mp3(path: Path, artist: str = "", title: str = "", album: str = "", duration: int = 12) -> Path:
    cmd = [
        "ffmpeg", "-y", "-v", "error",
        "-f", "lavfi", "-i", f"sine=frequency=440:duration={duration}",
        "-c:a", "libmp3lame", "-b:a", "64k",
    ]
    if artist:
        cmd += ["-metadata", f"artist={artist}"]
    if title:
        cmd += ["-metadata", f"title={title}"]
    if album:
        cmd += ["-metadata", f"album={album}"]
    cmd += ["-id3v2_version", "3", str(path)]
    subprocess.run(cmd, check=True)
    return path


def _make_cover_jpg(path: Path, size: int = 1000, color: str = "navy") -> Path:
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", f"color=c={color}:size={size}x{size}:d=1",
            "-frames:v", "1", "-q:v", "2", str(path),
        ],
        check=True,
    )
    # Ensure JPEG is > 10KB (solid color can compress small; add slight noise)
    if path.stat().st_size <= 10000:
        subprocess.run(
            [
                "ffmpeg", "-y", "-v", "error",
                "-f", "lavfi", "-i", f"color=c={color}:size={size}x{size}:d=1,noise=alls=25:allf=t+u",
                "-frames:v", "1", "-q:v", "2", str(path),
            ],
            check=True,
        )
    return path


@pytest.fixture()
def cover_server(tmp_path_factory):
    srv_dir = tmp_path_factory.mktemp("cover_srv")
    _make_cover_jpg(srv_dir / "arabic_cover.jpg", 1000, "darkblue")
    _make_cover_jpg(srv_dir / "english_cover.jpg", 1000, "darkred")
    _make_cover_jpg(srv_dir / "manual_cover.jpg", 1000, "darkgreen")

    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(srv_dir))

    class QuietHandler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=str(srv_dir), **kwargs)

        def log_message(self, format, *args):
            pass

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler)
    port = httpd.server_address[1]
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        httpd.shutdown()
        httpd.server_close()


@pytest.fixture()
def isolated_env(tmp_path, monkeypatch):
    cfg_dir = tmp_path / "config"
    data_dir = tmp_path / "data"
    watch_dir = tmp_path / "watch"
    for d in (
        cfg_dir,
        cfg_dir / "py_packages",
        data_dir / "inbox",
        data_dir / "done",
        data_dir / "review",
        data_dir / "processing" / "_staging",
        watch_dir / "folder_a",
        watch_dir / "folder_b",
    ):
        d.mkdir(parents=True, exist_ok=True)

    import app.config as cfg

    monkeypatch.setattr(cfg, "CONFIG_DIR", str(cfg_dir))
    monkeypatch.setattr(cfg, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(cfg, "WATCH_ROOT", str(watch_dir))
    monkeypatch.setattr(cfg, "PY_PACKAGES_DIR", str(cfg_dir / "py_packages"))
    monkeypatch.setattr(cfg, "SETTINGS_PATH", str(cfg_dir / "settings.json"))
    monkeypatch.setattr(cfg, "DB_PATH", str(cfg_dir / "state.db"))
    monkeypatch.setattr(cfg, "DEFAULT_INBOX_DIR", str(data_dir / "inbox"))
    monkeypatch.setattr(cfg, "DEFAULT_DONE_DIR", str(data_dir / "done"))
    monkeypatch.setattr(cfg, "DEFAULT_REVIEW_DIR", str(data_dir / "review"))
    monkeypatch.setattr(cfg, "DEFAULT_DUPLICATES_DIR", str(data_dir / "duplicates"))
    monkeypatch.setattr(cfg, "PROCESSING_DIR", str(data_dir / "processing"))
    monkeypatch.setattr(cfg, "STAGING_DIR", str(data_dir / "processing" / "_staging"))
    monkeypatch.setenv("FILE_STABILITY_SECONDS", "2")
    monkeypatch.setenv("WATCH_POLL_INTERVAL", "2")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "")
    monkeypatch.setenv("GEMINI_API_KEY", "")

    return {
        "root": tmp_path,
        "config": cfg_dir,
        "data": data_dir,
        "watch": watch_dir,
    }


def test_smart_ar_classification():
    import mp3_organizer

    # Arabic script
    assert mp3_organizer.is_arabic_song("عمرو دياب", "تملي معاك", None, check_remote=False) is True
    # Known Arabic artist alias in Latin
    assert mp3_organizer.is_arabic_song("Amr Diab", "Tamally Maak", None, check_remote=False) is True
    assert mp3_organizer.is_arabic_song("Ehab Tawfiq", "Allah Aleik", None, check_remote=False) is True
    # Matched candidate with Arabic script
    assert mp3_organizer.is_arabic_song(
        "Unknown", "Track", {"artist": "إليسا", "title": "أجمل إحساس", "album": ""}, check_remote=False
    ) is True
    # Foreign English song stays non-Arabic
    assert mp3_organizer.is_arabic_song(
        "Coldplay", "Yellow", {"artist": "Coldplay", "title": "Yellow", "album": "Parachutes"}, check_remote=False
    ) is False


def test_smart_ar_preserves_english_and_arabizes_arabic(isolated_env, cover_server, tmp_path):
    import argparse
    import mp3_organizer

    ar_mp3 = _make_mp3(tmp_path / "Amr Diab - Tamally Maak.mp3", artist="Amr Diab", title="Tamally Maak", duration=12)
    en_mp3 = _make_mp3(tmp_path / "Coldplay - Yellow.mp3", artist="Coldplay", title="Yellow", duration=12)

    def fake_match(artist, title, dur, lang):
        if "Amr" in artist or "عمرو" in artist:
            return {
                "source": "itunes_eg",
                "artist": "عمرو دياب",
                "title": "تملي معاك",
                "album": "تملي معاك",
                "album_id": "1",
                "duration": 12,
                "cover_url": f"{cover_server}/arabic_cover.jpg",
                "score": 0.96,
            }
        return {
            "source": "deezer",
            "artist": "Coldplay",
            "title": "Yellow",
            "album": "Parachutes",
            "album_id": "2",
            "duration": 12,
            "cover_url": f"{cover_server}/english_cover.jpg",
            "score": 0.98,
        }

    args = argparse.Namespace(lang="smart-ar", allow_low_confidence=False, update_album=False, album_cover_url=None)
    with mock.patch.object(mp3_organizer, "find_best_match", side_effect=fake_match):
        m_ar = mp3_organizer.build_manifest(str(ar_mp3), args)
        m_en = mp3_organizer.build_manifest(str(en_mp3), args)

    assert m_ar["tracks"][0]["is_arabic"] is True
    assert m_ar["tracks"][0]["artist"] == "عمرو دياب"
    assert m_ar["tracks"][0]["title"] == "تملي معاك"

    assert m_en["tracks"][0]["is_arabic"] is False
    assert m_en["tracks"][0]["artist"] == "Coldplay"
    assert m_en["tracks"][0]["title"] == "Yellow"


def test_processor_move_done_review_album_and_inplace(isolated_env, cover_server):
    import mp3_organizer
    from app.db import Database
    from app.processor import ProcessorService

    db = Database(str(isolated_env["config"] / "state.db"))
    proc = ProcessorService(db)
    proc.start()
    try:
        def fake_match(artist, title, dur, lang):
            if "Yellow" in title or "Coldplay" in artist:
                return {
                    "source": "deezer",
                    "artist": "Coldplay",
                    "title": "Yellow",
                    "album": "Parachutes",
                    "album_id": "2",
                    "duration": 12,
                    "cover_url": f"{cover_server}/english_cover.jpg",
                    "score": 0.95,
                }
            if "تملي" in title or "Amr" in artist or "Tamally" in title:
                return {
                    "source": "itunes_eg",
                    "artist": "عمرو دياب",
                    "title": "تملي معاك",
                    "album": "تملي معاك",
                    "album_id": "1",
                    "duration": 12,
                    "cover_url": f"{cover_server}/arabic_cover.jpg",
                    "score": 0.94,
                }
            return None

        with mock.patch.object(mp3_organizer, "find_best_match", side_effect=fake_match):
            # 1. Single HIGH confidence (move mode)
            f1 = _make_mp3(isolated_env["data"] / "inbox" / "Coldplay - Yellow.mp3", artist="Coldplay", title="Yellow")
            j1 = proc.enqueue_path(str(f1), origin="watch", mode="move", lang="smart-ar", save_covers=True)

            # 2. Single UNMATCHED (move mode -> review)
            f2 = _make_mp3(isolated_env["data"] / "inbox" / "mystery_track_99.mp3", artist="Unknown", title="Mystery")
            j2 = proc.enqueue_path(str(f2), origin="watch", mode="move", lang="smart-ar", save_covers=True)

            # 3. Album folder (move mode -> creates cover.jpg poster)
            alb_dir = isolated_env["data"] / "inbox" / "TestAlbum"
            alb_dir.mkdir()
            _make_mp3(alb_dir / "01 Yellow.mp3", artist="Coldplay", title="Yellow")
            _make_mp3(alb_dir / "02 Yellow.mp3", artist="Coldplay", title="Yellow")
            j3 = proc.enqueue_path(str(alb_dir), origin="watch", mode="move", lang="smart-ar", save_covers=True)

            # 4. In-place mode
            f4 = _make_mp3(isolated_env["watch"] / "folder_b" / "Coldplay - Yellow.mp3", artist="Coldplay", title="Yellow")
            j4 = proc.enqueue_path(
                str(f4),
                origin="watch",
                mode="in_place",
                output_dir=str(isolated_env["watch"] / "folder_b"),
                lang="smart-ar",
                save_covers=True,
            )

            # Wait for queue to finish
            deadline = time.time() + 25
            while time.time() < deadline:
                statuses = [db.get_job(j["id"])["status"] for j in (j1, j2, j3, j4)]
                if all(s in ("done", "review", "failed", "skipped") for s in statuses):
                    break
                time.sleep(0.2)

            r1 = db.get_job(j1["id"])
            assert r1["status"] == "done", r1
            assert Path(r1["final_path"]).is_file()
            assert (isolated_env["data"] / "done" / "covers" / "Coldplay - Yellow.jpg").is_file()
            assert mp3_organizer.verify_target(r1["final_path"], 500, None) == 0

            r2 = db.get_job(j2["id"])
            assert r2["status"] == "review", r2
            reviews = db.list_review_items("pending")
            assert len(reviews) == 1
            rv = reviews[0]
            assert Path(rv["manifest_path"]).is_file()

            # Apply review manually
            applied = proc.apply_review(
                rv["id"],
                [{
                    "source_file": "mystery_track_99.mp3",
                    "artist": "فنان عربي",
                    "title": "أغنية نادرة",
                    "album": "ألبوم قديم",
                    "cover_url": f"{cover_server}/manual_cover.jpg",
                }],
            )
            assert applied["ok"] is True
            assert Path(applied["final_path"]).is_file()
            assert "فنان عربي - أغنية نادرة" in applied["final_path"]
            assert mp3_organizer.verify_target(applied["final_path"], 500, None) == 0

            r3 = db.get_job(j3["id"])
            assert r3["status"] == "done", r3
            assert (Path(r3["final_path"]) / "cover.jpg").is_file()
            assert mp3_organizer.verify_target(r3["final_path"], 500, None) == 0

            r4 = db.get_job(j4["id"])
            assert r4["status"] == "done", r4
            assert Path(r4["final_path"]).parent == isolated_env["watch"] / "folder_b"
            assert mp3_organizer.verify_target(r4["final_path"], 500, None) == 0
    finally:
        proc.stop()
        db.close()


def test_multi_folder_watcher_and_inplace_dedup(isolated_env, cover_server):
    import mp3_organizer
    from app.db import Database
    from app.processor import ProcessorService
    from app.watcher import FolderWatcher

    db = Database(str(isolated_env["config"] / "state.db"))
    proc = ProcessorService(db)
    watcher = FolderWatcher(db, proc)

    wf_a = db.create_watch_folder({
        "name": "مجلد أ",
        "path": str(isolated_env["watch"] / "folder_a"),
        "mode": "move",
        "output_dir": str(isolated_env["data"] / "done"),
        "review_dir": str(isolated_env["data"] / "review"),
        "recursive": True,
        "lang": "smart-ar",
        "save_covers": True,
    })
    wf_b = db.create_watch_folder({
        "name": "مجلد ب",
        "path": str(isolated_env["watch"] / "folder_b"),
        "mode": "in_place",
        "output_dir": str(isolated_env["watch"] / "folder_b"),
        "review_dir": str(isolated_env["data"] / "review"),
        "recursive": True,
        "lang": "smart-ar",
        "save_covers": False,
    })
    assert wf_a["id"] != wf_b["id"]

    f_a = _make_mp3(isolated_env["watch"] / "folder_a" / "song_a.mp3", artist="Coldplay", title="Yellow")
    f_b = _make_mp3(isolated_env["watch"] / "folder_b" / "song_b.mp3", artist="Coldplay", title="Yellow")

    def fake_match(artist, title, dur, lang):
        return {
            "source": "deezer",
            "artist": "Coldplay",
            "title": "Yellow",
            "album": "Parachutes",
            "album_id": "2",
            "duration": 12,
            "cover_url": f"{cover_server}/english_cover.jpg",
            "score": 0.96,
        }

    proc.start()
    try:
        with mock.patch.object(mp3_organizer, "find_best_match", side_effect=fake_match):
            # First scan registers stability baseline (must enqueue 0)
            assert watcher.scan_once() == 0
            time.sleep(2.2)
            # Second scan after stability wait enqueues both files
            assert watcher.scan_once() == 2

            deadline = time.time() + 20
            while time.time() < deadline:
                jobs = db.list_jobs()
                if len(jobs) == 2 and all(j["status"] == "done" for j in jobs):
                    break
                time.sleep(0.2)

            jobs = db.list_jobs()
            assert all(j["status"] == "done" for j in jobs), jobs
            assert not f_a.exists()  # moved out
            assert (isolated_env["data"] / "done" / "Coldplay - Yellow.mp3").is_file()

            # Rescanning folder_b (in_place) must NOT re-enqueue already processed file
            assert watcher.scan_once() == 0
            time.sleep(2.2)
            assert watcher.scan_once() == 0
    finally:
        proc.stop()
        db.close()


def test_ai_resolver_and_downloader_helpers(isolated_env):
    from app import ai_resolver, downloader

    # JSON extraction including markdown fences
    parsed = ai_resolver.extract_json_object('```json\n{"is_arabic": true, "artist": "عمرو دياب", "title": "نور العين"}\n```')
    assert parsed == {"is_arabic": True, "artist": "عمرو دياب", "title": "نور العين"}

    # Graceful fallback on API failure
    with mock.patch.object(ai_resolver, "_call_gemini", side_effect=RuntimeError("network down")):
        res = ai_resolver.resolve_track_metadata("foo.mp3", {}, {}, "smart-ar", api_key="fake-key")
        assert res is None

    # Auto-fallback on HTTP 404 during test_gemini_connection
    import urllib.error

    err_404 = urllib.error.HTTPError(
        "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent",
        404,
        "Not Found",
        hdrs=None,
        fp=io.BytesIO(b'{"error":{"message":"models/gemini-2.5-flash is not found"}}'),
    )
    with mock.patch.object(ai_resolver, "_call_gemini", side_effect=[err_404, '{"status": "ok"}']), \
         mock.patch.object(ai_resolver, "list_available_models", return_value=["gemini-flash-latest", "gemini-3.6-flash"]):
        conn = ai_resolver.test_gemini_connection("fake-key", model="gemini-2.5-flash")
        assert conn["ok"] is True
        assert conn["resolved_model"] == "gemini-flash-latest"
        assert "gemini-flash-latest" in conn["available_models"]

    # URL validation
    assert downloader.validate_url("https://www.youtube.com/watch?v=abc") == "https://www.youtube.com/watch?v=abc"
    with pytest.raises(ValueError):
        downloader.validate_url("file:///etc/passwd")
    with pytest.raises(ValueError):
        downloader.validate_url("javascript:alert(1)")

    # Command construction with and without cookies
    cmd_no_cookies = downloader.build_ytdlp_command("https://example.com/song", "/tmp/out", cookies_file=None)
    assert "--cookies" not in cmd_no_cookies
    assert "--remote-components" in cmd_no_cookies
    assert "ejs:github" in cmd_no_cookies
    assert "-f" in cmd_no_cookies and "bestaudio/best" in cmd_no_cookies
    cookies_file = isolated_env["config"] / "cookies.txt"
    orig_cookie_text = "# Netscape HTTP Cookie File\nexample.com\tTRUE\t/\tFALSE\t0\ta\tb\n"
    cookies_file.write_text(orig_cookie_text, encoding="utf-8")
    cmd_cookies = downloader.build_ytdlp_command("https://example.com/song", "/tmp/out", cookies_file=str(cookies_file))
    assert "--cookies" in cmd_cookies

    # download_audio must copy cookies.txt to a temp file so yt-dlp cannot mutate the original
    passed_cookie_paths: list[str] = []

    def fake_run(cmd, **kwargs):
        if "--cookies" in cmd:
            cp = cmd[cmd.index("--cookies") + 1]
            passed_cookie_paths.append(cp)
            # Simulate yt-dlp overwriting/shrinking the passed cookies file
            Path(cp).write_text("# truncated by yt-dlp\n", encoding="utf-8")
        out_tmpl = cmd[cmd.index("-o") + 1]
        out_dir = Path(out_tmpl).parent
        (out_dir / "demo.mp3").write_bytes(b"ID3dummy")
        return subprocess.CompletedProcess(cmd, 0, stdout='{"title":"demo"}\n', stderr="")

    with mock.patch.object(subprocess, "run", side_effect=fake_run):
        res = downloader.download_audio(
            "https://example.com/song",
            staging_dir=str(isolated_env["data"] / "processing" / "_staging"),
            cookies_file=str(cookies_file),
        )
    assert passed_cookie_paths and Path(passed_cookie_paths[0]).resolve() != cookies_file.resolve()
    assert cookies_file.read_text(encoding="utf-8") == orig_cookie_text
    assert Path(res["file_path"]).is_file()


def test_telegram_bot_flows(isolated_env):
    from app import config
    from app.db import Database
    from app.processor import ProcessorService
    from app.telegram_bot import TelegramBotService

    config.update_settings({
        "telegram_bot_token": "12345:FAKE",
        "telegram_allowed_users": "111",
    })
    db = Database(str(isolated_env["config"] / "state.db"))
    proc = ProcessorService(db)
    bot = TelegramBotService(db, proc)
    sent: list[tuple[str, str]] = []
    bot._send_message = lambda cid, text: sent.append((str(cid), text))

    # Unauthorized user blocked
    bot.handle_update({"message": {"chat": {"id": 999}, "from": {"id": 999}, "text": "/start"}})
    assert any("غير مصرح" in m for _, m in sent)

    sent.clear()
    # Authorized /start and /status
    bot.handle_update({"message": {"chat": {"id": 111}, "from": {"id": 111}, "text": "/start"}})
    bot.handle_update({"message": {"chat": {"id": 111}, "from": {"id": 111}, "text": "/status"}})
    assert any("Richeh MP3 Organizer" in m for _, m in sent)
    assert any("حالة Richeh MP3 Organizer" in m for _, m in sent)

    # URL message queues download job
    with mock.patch.object(proc, "enqueue_url_download") as mock_dl:
        bot.handle_update({
            "message": {"chat": {"id": 111}, "from": {"id": 111}, "text": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"}
        })
        mock_dl.assert_called_once()

    db.close()


def test_web_api_endpoints_and_security(isolated_env, tmp_path):
    from app.web import create_app

    app = create_app()
    with TestClient(app) as client:
        assert client.get("/").status_code == 200
        assert client.get("/api/health").json() == {"status": "healthy"}
        stats = client.get("/api/stats")
        assert stats.status_code == 200
        assert "jobs" in stats.json()
        assert "ytdlp" in stats.json()

        # Path traversal rejected in /api/fs/list
        assert client.get("/api/fs/list?path=/etc").status_code == 403
        # Valid root listing works
        fs_ok = client.get("/api/fs/list")
        assert fs_ok.status_code == 200
        assert len(fs_ok.json()["dirs"]) >= 2

        # Watch folder CRUD
        new_wf = client.post("/api/watch-folders", json={
            "name": "مجلد تجريبي",
            "path": str(isolated_env["watch"] / "folder_a"),
            "mode": "move",
            "lang": "smart-ar",
        })
        assert new_wf.status_code == 200
        wf_id = new_wf.json()["id"]

        # Reject outside allowed roots
        bad_wf = client.post("/api/watch-folders", json={
            "name": "خطأ",
            "path": "/etc",
            "mode": "move",
        })
        assert bad_wf.status_code == 403

        assert client.put(f"/api/watch-folders/{wf_id}", json={"enabled": False}).json()["enabled"] == 0
        assert client.delete(f"/api/watch-folders/{wf_id}").status_code == 200

        # Settings masking
        s = client.put("/api/settings", json={"gemini_api_key": "AIzaSecretTestKey9999", "gemini_enabled": True})
        assert s.status_code == 200
        assert "••••" in s.json()["gemini_api_key"]
        assert s.json()["gemini_api_key_set"] is True

        # Gemini test & models endpoints
        from app import ai_resolver
        with mock.patch.object(ai_resolver, "list_available_models", return_value=["gemini-flash-latest", "gemini-3.6-flash"]):
            gm = client.post("/api/settings/gemini-models", json={})
            assert gm.status_code == 200
            assert gm.json()["ok"] is True
            assert "gemini-flash-latest" in gm.json()["models"]
        with mock.patch.object(ai_resolver, "test_gemini_connection", return_value={"ok": True, "message": "ok", "resolved_model": "gemini-flash-latest", "available_models": ["gemini-flash-latest"]}):
            tg = client.post("/api/settings/test-gemini", json={})
            assert tg.status_code == 200
            assert tg.json()["resolved_model"] == "gemini-flash-latest"

        # Reject non-MP3 upload
        bad_up = client.post("/api/upload", files={"files": ("note.txt", b"hello", "text/plain")})
        assert bad_up.status_code == 400

        # Upload real MP3 (mock worker to avoid live HTTP)
        mp3_path = _make_mp3(tmp_path / "upload_test.mp3", artist="Test", title="Song")
        with mock.patch.object(app.state.processor, "enqueue_path", return_value={"id": 999}):
            ok_up = client.post(
                "/api/upload",
                files={"files": ("upload_test.mp3", mp3_path.read_bytes(), "audio/mpeg")},
            )
            assert ok_up.status_code == 200
            assert ok_up.json()["ok"] is True

        # yt-dlp status & cookies upload/delete
        assert client.get("/api/ytdlp/status").status_code == 200
        up_ck = client.post("/api/ytdlp/cookies", files={"file": ("cookies.txt", b"# Netscape\n", "text/plain")})
        assert up_ck.status_code == 200
        assert up_ck.json()["status"]["cookies_present"] is True
        del_ck = client.delete("/api/ytdlp/cookies")
        assert del_ck.status_code == 200
        assert del_ck.json()["status"]["cookies_present"] is False

        # Review AI resolve endpoint (missing key -> 400, mocked success -> 200)
        import mp3_organizer
        rv_dir = isolated_env["data"] / "review" / "job_ai_test"
        rv_dir.mkdir(parents=True, exist_ok=True)
        rv_mp3 = _make_mp3(rv_dir / "messy_yt_title.mp3", artist="CVT", title="messy")
        manifest_path = rv_dir / "plan.json"
        manifest_path.write_text(
            json.dumps({
                "target": str(rv_mp3),
                "is_dir": False,
                "base_dir": str(rv_dir),
                "album_poster": {},
                "tracks": [{
                    "source_file": "messy_yt_title.mp3",
                    "duration": 12.0,
                    "artist": "CVT",
                    "title": "messy",
                    "album": "",
                    "cover_url": "",
                    "confidence": "UNMATCHED",
                    "score": 0.0,
                }],
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        rv_job = app.state.db.create_job(source_path=str(rv_mp3), original_name="messy_yt_title.mp3", status="review")
        rv_item = app.state.db.create_review_item(
            job_id=rv_job["id"],
            target_path=str(rv_mp3),
            manifest_path=str(manifest_path),
            output_dir=str(isolated_env["data"] / "done"),
            mode="move",
            lang="smart-ar",
        )
        client.put("/api/settings", json={"clear_gemini_api_key": True})
        assert client.post(f"/api/reviews/{rv_item['id']}/ai-resolve").status_code == 400

        client.put("/api/settings", json={"gemini_api_key": "AIzaValidTestKey1234", "gemini_enabled": True})
        with mock.patch.object(
            ai_resolver,
            "resolve_track_metadata",
            return_value={"is_arabic": True, "artist": "أمينة", "title": "اعمل عبيط", "search_query": "أمينة اعمل عبيط"},
        ), mock.patch.object(
            mp3_organizer,
            "find_best_match",
            return_value={
                "source": "itunes_eg",
                "artist": "أمينة",
                "title": "اعمل عبيط",
                "album": "سينجل",
                "duration": 12,
                "cover_url": "https://example.com/cover.jpg",
                "score": 0.92,
            },
        ):
            ai_resp = client.post(f"/api/reviews/{rv_item['id']}/ai-resolve")
            assert ai_resp.status_code == 200
            data = ai_resp.json()
            assert data["resolved_count"] == 1
            assert data["matched_covers"] == 1
            assert data["tracks"][0]["artist"] == "أمينة"
            assert data["tracks"][0]["cover_url"] == "https://example.com/cover.jpg"
            saved = json.loads(manifest_path.read_text(encoding="utf-8"))
            assert saved["tracks"][0]["artist"] == "أمينة"

        # Upload cover (479x640) & apply with relaxed min_res + square crop
        portrait_jpg = tmp_path / "portrait_479x640.jpg"
        subprocess.run(
            [
                "ffmpeg", "-y", "-v", "error",
                "-f", "lavfi", "-i", "color=c=purple:size=479x640:d=1,noise=alls=25:allf=t+u",
                "-frames:v", "1", "-q:v", "2", str(portrait_jpg),
            ],
            check=True,
        )
        up_cov = client.post(
            f"/api/reviews/{rv_item['id']}/upload-cover",
            files={"file": ("portrait.jpg", portrait_jpg.read_bytes(), "image/jpeg")},
        )
        assert up_cov.status_code == 200
        cov_data = up_cov.json()
        assert client.get(cov_data["preview_url"]).status_code == 200
        app_resp = client.post(
            f"/api/reviews/{rv_item['id']}/apply",
            json={
                "tracks": [{
                    "source_file": "messy_yt_title.mp3",
                    "artist": "السلطان وأمينة",
                    "title": "اعمل عبيط",
                    "cover_url": cov_data["cover_path"],
                    "crop": "square",
                }]
            },
        )
        assert app_resp.status_code == 200, app_resp.text
        final_mp3 = app_resp.json()["final_path"]
        assert mp3_organizer.verify_target(final_mp3, 400, None) == 0


def test_download_image_webp_square_and_auto_video_thumb(isolated_env, tmp_path):
    import mp3_organizer
    from app import config
    from app.db import Database
    from app.processor import ProcessorService, derive_youtube_thumbnail

    # 1. Portrait 479x640 + square crop at min_res=200 -> 479x479 JPEG
    portrait = tmp_path / "p479.jpg"
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", "color=c=teal:size=479x640:d=1,noise=alls=25:allf=t+u",
            "-frames:v", "1", "-q:v", "2", str(portrait),
        ],
        check=True,
    )
    out_sq = tmp_path / "out_sq.jpg"
    w, h = mp3_organizer.download_image(str(portrait), str(out_sq), crop="square", min_res=200)
    assert w == h and w in (478, 479)

    # 2. Non-JPEG/PNG format (BMP, or WebP if encoder available) auto-converted to JPEG
    alt_src = tmp_path / "sample.bmp"
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", "color=c=orange:size=600x600:d=1,noise=alls=25:allf=t+u",
            "-frames:v", "1", str(alt_src),
        ],
        check=True,
    )
    out_jpg = tmp_path / "out_from_bmp.jpg"
    w2, h2 = mp3_organizer.download_image(str(alt_src), str(out_jpg), min_res=200)
    assert (w2, h2) == (600, 600)
    info = mp3_organizer.ffprobe_json(str(out_jpg))
    assert info["streams"][0]["codec_name"] == "mjpeg"

    # 3. YouTube thumbnail URL derivation
    assert derive_youtube_thumbnail("https://youtu.be/T0hZxCzSPOM") == "https://i.ytimg.com/vi/T0hZxCzSPOM/hqdefault.jpg"
    assert derive_youtube_thumbnail("https://www.youtube.com/watch?v=wtiOwwIHOhw&list=PL123") == "https://i.ytimg.com/vi/wtiOwwIHOhw/hqdefault.jpg"

    # 4. Auto video thumbnail fallback when AI gives clean name & no official cover matched
    thumb_16x9 = tmp_path / "thumb_1280x720.jpg"
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", "color=c=darkblue:size=1280x720:d=1,noise=alls=25:allf=t+u",
            "-frames:v", "1", "-q:v", "2", str(thumb_16x9),
        ],
        check=True,
    )
    config.update_settings({"gemini_api_key": "AIzaKey", "gemini_enabled": True, "auto_video_thumbnail": True})
    db = Database(str(isolated_env["config"] / "state.db"))
    proc = ProcessorService(db)
    src_mp3 = _make_mp3(isolated_env["data"] / "inbox" / "yt_mahragan.mp3", artist="Chan", title="Title")
    job = db.create_job(source_path=str(src_mp3), original_name="yt_mahragan.mp3", origin="web_url")

    from app import ai_resolver
    with mock.patch.object(mp3_organizer, "find_best_match", return_value=None), \
         mock.patch.object(
             ai_resolver,
             "resolve_track_metadata",
             return_value={"is_arabic": True, "artist": "السلطان وأمينة", "title": "اعمل عبيط", "search_query": "السلطان وأمينة اعمل عبيط"},
         ):
        proc._handle_process_path({
            "kind": "process_path",
            "job_id": job["id"],
            "source_path": str(src_mp3),
            "real_path": os.path.realpath(src_mp3),
            "mode": "move",
            "output_dir": str(isolated_env["data"] / "done"),
            "review_dir": str(isolated_env["data"] / "review"),
            "lang": "smart-ar",
            "save_covers": True,
            "thumbnail_url": str(thumb_16x9),
        })

    done_job = db.get_job(job["id"])
    assert done_job["status"] == "done", done_job
    assert Path(done_job["final_path"]).is_file()
    out_info = mp3_organizer.read_mp3_info(done_job["final_path"])
    assert len(out_info["pics"]) == 1
    assert out_info["pics"][0]["width"] == out_info["pics"][0]["height"] == 720
    db.close()


def test_plex_client_and_api(isolated_env):
    from app import config, plex_client
    from app.web import create_app

    # 1. JSON section parsing & music sorting first
    fake_json = json.dumps({
        "MediaContainer": {
            "Directory": [
                {"key": "1", "title": "Movies", "type": "movie", "Location": [{"path": "/data/movies"}]},
                {"key": "5", "title": "Arabic Music", "type": "artist", "Location": [{"path": "/data/music"}]},
            ]
        }
    }).encode("utf-8")

    class FakeResp:
        status = 200

        def __init__(self, payload: bytes):
            self._payload = payload

        def read(self):
            return self._payload

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    seen_urls: list[str] = []

    def fake_urlopen(req, timeout=10):
        seen_urls.append(req.full_url)
        if "/refresh" in req.full_url:
            return FakeResp(b"")
        return FakeResp(fake_json)

    with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
        sections = plex_client.list_sections("http://192.0.2.10:32400/", "SECRET_TOK")
        assert sections[0]["id"] == "5" and sections[0]["type"] == "artist"
        ok, msg = plex_client.refresh_section(
            "http://192.0.2.10:32400",
            "SECRET_TOK",
            "5",
            scan_path="/data/music/MP3-Organizer",
        )
        assert ok is True
        assert "path=%2Fdata%2Fmusic%2FMP3-Organizer" in seen_urls[-1]

        # Force refresh issues path scan AND separate force=1 call
        seen_urls.clear()
        ok_f, msg_f = plex_client.refresh_section(
            "http://192.0.2.10:32400",
            "SECRET_TOK",
            "5",
            scan_path="/data/music/MP3-Organizer",
            force=True,
        )
        assert ok_f is True
        assert any("path=%2Fdata%2Fmusic%2FMP3-Organizer" in u for u in seen_urls)
        assert any(u.endswith("/refresh?force=1") for u in seen_urls)

    # 2. XML fallback parsing
    fake_xml = b'<MediaContainer><Directory key="2" title="Music" type="artist"><Location path="/data/music"/></Directory></MediaContainer>'
    with mock.patch("urllib.request.urlopen", return_value=FakeResp(fake_xml)):
        secs_xml = plex_client.list_sections("http://192.0.2.10:32400", "SECRET_TOK")
        assert len(secs_xml) == 1 and secs_xml[0]["id"] == "2"

    # 3. API masking & endpoints + debounced PlexNotifier
    app = create_app()
    with TestClient(app) as client:
        saved = client.put("/api/settings", json={
            "plex_url": "http://192.0.2.10:32400",
            "plex_token": "PlexSuperSecretToken1234",
            "plex_section_id": "5",
            "plex_scan_path": "/data/music/MP3-Organizer",
            "plex_enabled": True,
        })
        assert saved.status_code == 200
        assert "••••" in saved.json()["plex_token"]
        assert saved.json()["plex_token_set"] is True
        assert saved.json()["plex_status"]["enabled"] is True

        with mock.patch.object(
            plex_client,
            "test_connection",
            return_value={"ok": True, "message": "ok", "sections": [{"id": "5", "title": "Music", "type": "artist"}], "suggested_section_id": "5"},
        ):
            r_sec = client.post("/api/settings/plex-sections", json={})
            assert r_sec.status_code == 200
            assert r_sec.json()["suggested_section_id"] == "5"

        with mock.patch.object(plex_client, "refresh_section", return_value=(True, "refreshed")) as mock_ref, \
             mock.patch.object(plex_client, "refresh_item_by_query", return_value=1) as mock_item:
            r_ref = client.post("/api/settings/plex-refresh", json={})
            assert r_ref.status_code == 200
            assert r_ref.json()["ok"] is True
            mock_ref.assert_called_once()
            assert mock_ref.call_args.kwargs.get("force") is False

            r_force = client.post("/api/settings/plex-refresh", json={"force": True})
            assert r_force.status_code == 200
            assert mock_ref.call_args.kwargs.get("force") is True

            # Auto-trigger on edited done job uses force=True and item query refresh
            app.state.plex.debounce_seconds = 0.1
            app.state.plex._on_job_event({"id": 1, "status": "done", "_is_edit": True, "title": "Yellow"}, None)
            time.sleep(0.35)
            assert mock_ref.call_count == 3
            assert mock_ref.call_args.kwargs.get("force") is True
            mock_item.assert_called_once()


def test_edit_done_job_and_no_telegram_spam(isolated_env, tmp_path):
    import mp3_organizer
    from app.web import create_app

    app = create_app()
    with TestClient(app) as client:
        done_dir = isolated_env["data"] / "done"
        done_dir.mkdir(parents=True, exist_ok=True)
        orig_mp3 = _make_mp3(done_dir / "Old Artist - Old Song.mp3", artist="Old Artist", title="Old Song", album="Old Album")
        job = app.state.db.create_job(
            source_path=str(orig_mp3),
            original_name="https://www.youtube.com/watch?v=T0hZxCzSPOM",
            origin="web_url",
            item_type="file",
            status="done",
        )
        app.state.db.update_job(
            job["id"],
            final_name=orig_mp3.name,
            final_path=str(orig_mp3),
            artist="Old Artist",
            title="Old Song",
            album="Old Album",
        )

        # edit-info & audio preview
        ei = client.get(f"/api/jobs/{job['id']}/edit-info")
        assert ei.status_code == 200
        assert ei.json()["can_edit"] is True
        assert ei.json()["video_thumbnail_url"] == "https://i.ytimg.com/vi/T0hZxCzSPOM/hqdefault.jpg"
        assert client.get(f"/api/jobs/{job['id']}/audio").status_code == 200

        # upload new rectangular cover & edit song
        new_cov = tmp_path / "new_cover_800x600.jpg"
        subprocess.run(
            [
                "ffmpeg", "-y", "-v", "error",
                "-f", "lavfi", "-i", "color=c=crimson:size=800x600:d=1,noise=alls=25:allf=t+u",
                "-frames:v", "1", "-q:v", "2", str(new_cov),
            ],
            check=True,
        )
        up = client.post(
            f"/api/jobs/{job['id']}/upload-cover",
            files={"file": ("new.jpg", new_cov.read_bytes(), "image/jpeg")},
        )
        assert up.status_code == 200
        assert client.get(up.json()["preview_url"]).status_code == 200

        seen_events: list[dict] = []
        app.state.processor.add_notify_callback(lambda j, r: seen_events.append(j))
        tg_sent: list[str] = []
        app.state.tg_bot._token = "FAKE"
        app.state.tg_bot._send_message = lambda cid, text: tg_sent.append(text)
        app.state.tg_bot._send_photo_url_or_file = lambda *a, **kw: tg_sent.append("photo")

        ed = client.post(
            f"/api/jobs/{job['id']}/edit",
            json={
                "artist": "فنان جديد",
                "title": "أغنية معدّلة",
                "album": "ألبوم جديد",
                "cover_url": up.json()["cover_path"],
                "crop": "square",
            },
        )
        assert ed.status_code == 200, ed.text
        final_path = Path(ed.json()["final_path"])
        assert final_path.is_file()
        assert final_path.name == "فنان جديد - أغنية معدّلة.mp3"
        assert not orig_mp3.exists()
        assert (done_dir / "covers" / "فنان جديد - أغنية معدّلة.jpg").is_file()
        info = mp3_organizer.read_mp3_info(str(final_path))
        assert info["artist"] == "فنان جديد"
        assert info["title"] == "أغنية معدّلة"
        assert info["album"] == "ألبوم جديد"
        assert len(info["pics"]) == 1 and info["pics"][0]["width"] == info["pics"][0]["height"] == 600
        assert any(e.get("_is_edit") for e in seen_events)
        assert tg_sent == []


def test_duplicate_detection_and_actions(isolated_env, cover_server):
    import mp3_organizer
    from app import downloader
    from app.web import create_app

    app = create_app()
    with TestClient(app) as client:
        done_dir = isolated_env["data"] / "done"
        inbox_dir = isolated_env["data"] / "inbox"
        done_dir.mkdir(parents=True, exist_ok=True)
        inbox_dir.mkdir(parents=True, exist_ok=True)

        # Stage 1: URL / YouTube video_id duplicate check skips download
        existing_yt = _make_mp3(done_dir / "Coldplay - Yellow.mp3", artist="Coldplay", title="Yellow")
        orig_job = app.state.db.create_job(
            source_path=str(existing_yt),
            original_name="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            origin="web_url",
            status="done",
        )
        app.state.db.update_job(
            orig_job["id"],
            final_name="Coldplay - Yellow.mp3",
            final_path=str(existing_yt),
            artist="Coldplay",
            title="Yellow",
        )
        dup_url_job = app.state.db.create_job(
            source_path="https://youtu.be/dQw4w9WgXcQ",
            original_name="https://youtu.be/dQw4w9WgXcQ",
            origin="web_url",
            status="pending",
        )
        with mock.patch.object(downloader, "download_audio") as mock_dl:
            app.state.processor._handle_download_url({
                "kind": "download_url",
                "job_id": dup_url_job["id"],
                "url": "https://youtu.be/dQw4w9WgXcQ",
                "lang": "smart-ar",
                "save_covers": True,
                "output_dir": str(done_dir),
                "review_dir": str(isolated_env["data"] / "review"),
            })
            mock_dl.assert_not_called()
        assert app.state.db.get_job(dup_url_job["id"])["status"] == "duplicate"

        # Stage 2: Processing duplicate MP3 routes to /data/duplicates instead of creating (2).mp3
        def fake_match(artist, title, dur, lang):
            return {
                "source": "deezer",
                "artist": "Coldplay",
                "title": "Yellow",
                "album": "Parachutes",
                "album_id": "2",
                "duration": 12,
                "cover_url": f"{cover_server}/english_cover.jpg",
                "score": 0.97,
            }

        def run_dup_copy(name: str):
            f = _make_mp3(inbox_dir / name, artist="Coldplay", title="Yellow")
            j = app.state.db.create_job(source_path=str(f), original_name=name, origin="watch")
            with mock.patch.object(mp3_organizer, "find_best_match", side_effect=fake_match):
                app.state.processor._handle_process_path({
                    "kind": "process_path",
                    "job_id": j["id"],
                    "source_path": str(f),
                    "real_path": os.path.realpath(f),
                    "mode": "move",
                    "output_dir": str(done_dir),
                    "review_dir": str(isolated_env["data"] / "review"),
                    "lang": "smart-ar",
                    "save_covers": True,
                })
            return j["id"]

        j_del = run_dup_copy("dup_delete.mp3")
        j_rep = run_dup_copy("dup_replace.mp3")
        j_keep = run_dup_copy("dup_keep.mp3")

        assert app.state.db.get_job(j_del)["status"] == "duplicate"
        assert not (done_dir / "Coldplay - Yellow (2).mp3").exists()

        dups = client.get("/api/duplicates?status=pending").json()
        assert len(dups) == 3
        by_job = {d["job_id"]: d for d in dups}

        # Audio preview endpoints work
        d_del = by_job[j_del]
        assert client.get(f"/api/duplicates/{d_del['id']}/audio/duplicate").status_code == 200
        assert client.get(f"/api/duplicates/{d_del['id']}/audio/existing").status_code == 200

        # 1. Delete action
        assert client.post(f"/api/duplicates/{d_del['id']}/delete").status_code == 200
        assert not Path(d_del["duplicate_path"]).exists()
        assert existing_yt.is_file()

        # 2. Replace action triggers _is_edit notification (for Plex)
        events: list[dict] = []
        app.state.processor.add_notify_callback(lambda j, r: events.append(j))
        d_rep = by_job[j_rep]
        r_rep = client.post(f"/api/duplicates/{d_rep['id']}/replace")
        assert r_rep.status_code == 200
        assert Path(r_rep.json()["final_path"]).is_file()
        assert not Path(d_rep["duplicate_path"]).exists()
        assert any(e.get("_is_edit") and e.get("id") == j_rep for e in events)

        # 3. Keep-both action creates second copy in done/ and triggers Plex
        d_keep = by_job[j_keep]
        r_keep = client.post(f"/api/duplicates/{d_keep['id']}/keep-both")
        assert r_keep.status_code == 200
        assert Path(r_keep.json()["final_path"]).is_file()
        assert "(2)" in Path(r_keep.json()["final_path"]).name
        assert any(e.get("_is_edit") and e.get("id") == j_keep for e in events)

        assert client.get("/api/duplicates?status=pending").json() == []


def test_favicon_readex_font_and_jobs_filter(isolated_env):
    from fastapi.testclient import TestClient

    from app.web import create_app

    app = create_app()
    with TestClient(app) as client:
        # 1. Favicon & self-hosted Readex Pro font routes
        fav = client.get("/favicon.ico")
        assert fav.status_code == 200
        assert len(fav.content) > 100

        fav_png = client.get("/static/favicon-32x32.png")
        assert fav_png.status_code == 200

        brand_png = client.get("/static/brand-icon.png")
        assert brand_png.status_code == 200

        font = client.get("/static/fonts/readex-pro-arabic.woff2")
        assert font.status_code == 200
        assert font.content[:4] == b"wOF2"

        # 2. Index HTML exposes Readex Pro preload, favicon links, Jobs Log tab, and activeJobsList
        html = client.get("/").text
        assert "readex-pro-arabic.woff2" in html
        assert "/favicon.ico" in html
        assert 'id="tab-jobs"' in html
        assert 'id="panel-jobs"' in html
        assert 'id="activeJobsList"' in html

        # 3. Multi-status filtering on /api/jobs
        db = app.state.db
        j_pending = db.create_job(source_path="/tmp/p.mp3", original_name="p.mp3", status="pending")
        j_proc = db.create_job(source_path="/tmp/r.mp3", original_name="r.mp3", status="processing")
        j_done = db.create_job(source_path="/tmp/d.mp3", original_name="d.mp3", status="done")
        j_fail = db.create_job(source_path="/tmp/f.mp3", original_name="f.mp3", status="failed")

        active_csv = client.get("/api/jobs?status=pending,processing").json()
        active_csv_ids = {j["id"] for j in active_csv}
        assert {j_pending["id"], j_proc["id"]}.issubset(active_csv_ids)
        assert j_done["id"] not in active_csv_ids
        assert j_fail["id"] not in active_csv_ids

        active_alias = client.get("/api/jobs?status=active").json()
        active_alias_ids = {j["id"] for j in active_alias}
        assert {j_pending["id"], j_proc["id"]}.issubset(active_alias_ids)
        assert j_done["id"] not in active_alias_ids
        assert j_fail["id"] not in active_alias_ids
