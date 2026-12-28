#!/usr/bin/env python3
"""Organize single MP3 files or full album/compilation folders.

Zero third-party Python dependencies (standard library + ffmpeg/ffprobe).
Features:
  - Multi-source lookup via Deezer + Apple Music (US & EG/Arabic stores)
  - Strict confidence scoring (artist, title, duration, edition)
  - Lossless ID3v2.3 tagging & embedded high-res front cover (-c:a copy)
  - Per-song cover export to <dir>/covers/
  - Automatic full-album poster download (<dir>/cover.jpg|png)
  - Safe Plan -> Review -> Apply workflow for Arabic/custom titles & crops
  - Comprehensive --verify audit mode
"""

from __future__ import annotations

import argparse
import collections
import difflib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata
import urllib.parse
import urllib.request

INVALID_CHARS_RE = re.compile(r'[/\\:*?"<>|]')
ARABIC_RE = re.compile(r"[\u0600-\u06FF\u0750-\u077F\u08A0-\u08FF]")
ARABIC_DIACRITICS_RE = re.compile(r"[\u064B-\u065F\u0670\u0640]")
LEADING_TRACK_RE = re.compile(r"^\s*(?:\d+\s*[-._)]+\s*)+")
BAD_EDITION_RE = re.compile(r"\b(karaoke|instrumental|tribute|cover|remix|live|acoustic|concert|medley|demo)\b", re.IGNORECASE)

# Common Arab artist Latin <-> Arabic spelling groups (first Arabic entry is preferred for --lang ar)
ARTIST_ALIASES: list[tuple[str, list[str]]] = [
    ("إيهاب توفيق", ["ehab tawfiq", "ihab tawfiq", "ehab tawfik", "ihab tawfik", "إيهاب توفيق", "ايهاب توفيق"]),
    ("حميد الشاعري", ["hamid el shaeri", "hamid al sha'ery", "hamid el shaery", "hamid el shari", "hamid al shaari", "حميد الشاعري"]),
    ("محمد فؤاد", ["mohamed fouad", "mohammed fouad", "muhammad fouad", "محمد فؤاد"]),
    ("هشام عباس", ["hisham abbas", "hesham abbas", "هشام عباس"]),
    ("مصطفى قمر", ["mostafa amar", "mustafa amar", "moustafa amar", "مصطفى قمر"]),
    ("فارس", ["fares", "faris", "فارس"]),
    ("خالد عجاج", ["khaled aggag", "khaled agag", "خالد عجاج"]),
    ("علي حميدة", ["ali hemeida", "aly hemeida", "ali hemida", "علي حميدة", "على حميدة"]),
    ("علاء عبد الخالق", ["alaa abdel khalek", "alaa abd el khalek", "علاء عبد الخالق", "علاء عبدالخالق"]),
    ("علاء سلام", ["alaa salam", "alaa sallam", "علاء سلام"]),
    ("أمين سامي", ["amin samy", "amin sami", "أمين سامي", "امين سامي"]),
    ("محمد محيي", ["mohamed mouhie", "mohamed mohie", "mohamed mohy", "محمد محيي", "محمد محى"]),
    ("عمرو دياب", ["amr diab", "عمرو دياب"]),
    ("تامر حسني", ["tamer hosny", "tamer hosni", "تامر حسني"]),
    ("شيرين", ["sherine", "sherine abdel wahab", "شيرين", "شيرين عبد الوهاب"]),
    ("إليسا", ["elissa", "إليسا", "اليسا"]),
    ("نانسي عجرم", ["nancy ajram", "نانسي عجرم"]),
    ("محمد منير", ["mohamed mounir", "mohammed mounir", "محمد منير"]),
    ("حسام حسني", ["hossam hosny", "hosam hosny", "حسام حسني"]),
    ("أحمد جوهر", ["ahmed gohar", "أحمد جوهر", "احمد جوهر"]),
    ("هشام نور", ["hesham nour", "hisham nour", "هشام نور"]),
    ("نامق مجد الدين", ["nameq magd el din", "nameq", "نامق مجد الدين"]),
    ("إسلام", ["eslam", "islam", "إسلام", "اسلام"]),
    ("المجموعة", ["el magmooaa", "al magmo3a", "el magmooa", "المجموعة"]),
]

FRANCO_MAP = str.maketrans({
    "2": "a",
    "3": "a",
    "5": "k",
    "7": "h",
    "9": "q",
})

FRANCO_WORD_RE = re.compile(
    r"(?:\b[a-z]*[235789][a-z]+\b|\b[a-z]+[235789][a-z]*\b|"
    r"\b(?:habibi|habiby|ya|el|al|maak|ma3ak|omri|3omri|albi|2albi|leila|laila|saba|ghaly|ghali|hawa|qamar|amar|bhebak|bahebak|enta|inta|ana|ala|meen|min|fiha|beya|we|wela|wala|enta)\b)",
    re.IGNORECASE,
)

CONFIDENCE_THRESHOLD = 0.65
USER_AGENT = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"


def nfc(s: str) -> str:
    return unicodedata.normalize("NFC", s)


def has_arabic(s: str) -> bool:
    return bool(ARABIC_RE.search(s or ""))


def sanitize_filename(name: str) -> str:
    cleaned = INVALID_CHARS_RE.sub(" ", name)
    cleaned = re.sub(r"\s+", " ", cleaned).strip().strip(".")
    return cleaned or "Untitled"


def normalize_text(s: str, apply_franco: bool = True) -> str:
    s = nfc(s or "").lower().strip()
    s = ARABIC_DIACRITICS_RE.sub("", s)
    s = s.replace("أ", "ا").replace("إ", "ا").replace("آ", "ا")
    s = s.replace("ة", "ه").replace("ى", "ي").replace("ؤ", "و").replace("ئ", "ي")
    if apply_franco and not has_arabic(s):
        s = s.translate(FRANCO_MAP)
    s = re.sub(r"[\[\](){}'\"`~!@#$%^&*+=,.;:/\\?<>|-]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def artist_alias_group(name: str) -> tuple[str, list[str]] | None:
    norm = normalize_text(name)
    if not norm:
        return None
    for ar_canonical, aliases in ARTIST_ALIASES:
        for a in aliases:
            if norm == normalize_text(a):
                return ar_canonical, aliases
    return None


def preferred_artist_name(raw_artist: str, lang: str) -> str:
    if lang in ("ar", "smart-ar"):
        grp = artist_alias_group(raw_artist)
        if grp:
            return grp[0]
    return raw_artist.strip()


def has_franco_markers(text: str) -> bool:
    if not text or has_arabic(text):
        return False
    return bool(FRANCO_WORD_RE.search(text))


def is_arabic_song(q_artist: str, q_title: str, best: dict | None = None, check_remote: bool = True) -> bool:
    """Detect whether a track is Arabic (native script, known Arabic artist, or Franco-Arabic)."""
    if has_arabic(q_artist) or has_arabic(q_title):
        return True
    if artist_alias_group(q_artist) is not None:
        return True
    if best:
        if has_arabic(best.get("artist", "")) or has_arabic(best.get("title", "")) or has_arabic(best.get("album", "")):
            return True
        if artist_alias_group(best.get("artist", "")) is not None:
            return True
    if check_remote and has_franco_markers(f"{q_artist} {q_title}"):
        term = f"{q_artist} {q_title}".strip()
        if term:
            eg_results = search_itunes(term, country="eg", lang="ar_sa", limit=5)
            for cand in eg_results:
                if has_arabic(cand.get("artist", "")) or has_arabic(cand.get("title", "")):
                    if score_candidate(q_artist, q_title, 0.0, cand) >= 0.45:
                        return True
    return False


def similarity(a: str, b: str) -> float:
    na = normalize_text(a)
    nb = normalize_text(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    # Handle slight vowel differences in Arabic transliteration (e.g. e/i/a/o/u/ee/y)
    seq_ratio = difflib.SequenceMatcher(None, na, nb).ratio()
    sa = re.sub(r"[aeiouy]+", "", na.replace(" ", ""))
    sb = re.sub(r"[aeiouy]+", "", nb.replace(" ", ""))
    cons_ratio = difflib.SequenceMatcher(None, sa, sb).ratio() if (sa and sb and not has_arabic(na) and not has_arabic(nb)) else 0.0
    return max(seq_ratio, cons_ratio * 0.92)


def artist_similarity(query_artist: str, cand_artist: str) -> float:
    base = similarity(query_artist, cand_artist)
    grp_q = artist_alias_group(query_artist)
    grp_c = artist_alias_group(cand_artist)
    if grp_q and grp_c and grp_q[0] == grp_c[0]:
        return 1.0
    if grp_q:
        best = max(similarity(a, cand_artist) for a in grp_q[1])
        base = max(base, best)
    if grp_c:
        best = max(similarity(query_artist, a) for a in grp_c[1])
        base = max(base, best)
    return base


def ffprobe_json(path: str) -> dict:
    res = subprocess.run(
        [
            "ffprobe",
            "-v",
            "quiet",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            path,
        ],
        capture_output=True,
        text=True,
    )
    if res.returncode != 0:
        raise RuntimeError(f"ffprobe failed on {path}: {res.stderr.strip()}")
    return json.loads(res.stdout)


def read_mp3_info(path: str) -> dict:
    data = ffprobe_json(path)
    fmt = data.get("format", {})
    tags = {k.lower(): str(v).strip() for k, v in fmt.get("tags", {}).items()}
    streams = data.get("streams", [])
    audio_streams = [s for s in streams if s.get("codec_type") == "audio"]
    video_streams = [s for s in streams if s.get("codec_type") == "video"]
    pic_streams = [s for s in streams if s.get("disposition", {}).get("attached_pic") == 1]
    pics = [
        {
            "codec": s.get("codec_name", ""),
            "width": int(s.get("width", 0) or 0),
            "height": int(s.get("height", 0) or 0),
        }
        for s in pic_streams
    ]
    return {
        "duration": float(fmt.get("duration", 0.0) or 0.0),
        "artist": tags.get("artist", ""),
        "title": tags.get("title", ""),
        "album": tags.get("album", ""),
        "audio_count": len(audio_streams),
        "video_count": len(video_streams),
        "pics": pics,
    }


def extract_query_hints(filename: str, info: dict) -> tuple[str, str]:
    stem = os.path.splitext(nfc(os.path.basename(filename)))[0]
    stem_clean = LEADING_TRACK_RE.sub("", stem).strip()

    artist = info.get("artist", "").strip()
    title = info.get("title", "").strip()

    # Check if title itself carries "RealArtist - RealTitle" (common in compilation rips)
    if " - " in title:
        p_artist, p_title = title.split(" - ", 1)
        if p_artist.strip() and p_title.strip():
            artist, title = p_artist.strip(), p_title.strip()
    elif not title and " - " in stem_clean:
        p_artist, p_title = stem_clean.split(" - ", 1)
        artist = artist or p_artist.strip()
        title = p_title.strip()
    elif not title:
        title = stem_clean

    # Clean leading track numbers inside title (e.g. "02 Nesmet Saba")
    title = re.sub(r"^\d+\s+", "", title).replace("[", " ").replace("]", " ")
    title = re.sub(r"\s+", " ", title).strip()

    # If artist is still empty, check filename stem
    if not artist and " - " in stem_clean:
        artist = stem_clean.split(" - ", 1)[0].strip()

    return artist, title


def http_get_json(url: str, timeout: int = 12) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def upgrade_itunes_artwork(url: str, size: int = 1000) -> str:
    if not url:
        return ""
    return re.sub(r"/\d+x\d+bb\.(jpg|png)$", f"/{size}x{size}bb.jpg", url)


def search_deezer(query: str, limit: int = 8) -> list[dict]:
    url = "https://api.deezer.com/search?" + urllib.parse.urlencode({"q": query, "limit": limit})
    try:
        data = http_get_json(url).get("data", [])
    except Exception:
        return []
    out = []
    for item in data:
        album = item.get("album", {}) or {}
        artist = item.get("artist", {}) or {}
        cover_url = album.get("cover_xl") or album.get("cover_big") or ""
        if not cover_url:
            continue
        out.append({
            "source": "deezer",
            "artist": artist.get("name", "").strip(),
            "title": item.get("title", "").strip(),
            "album": album.get("title", "").strip(),
            "album_id": str(album.get("id", "")),
            "duration": int(item.get("duration", 0) or 0),
            "cover_url": cover_url,
        })
    return out


def search_itunes(query: str, country: str = "us", lang: str | None = None, limit: int = 8) -> list[dict]:
    params = {"term": query, "media": "music", "entity": "song", "country": country, "limit": limit}
    if lang:
        params["lang"] = lang
    url = "https://itunes.apple.com/search?" + urllib.parse.urlencode(params)
    try:
        data = http_get_json(url).get("results", [])
    except Exception:
        return []
    out = []
    for item in data:
        art = upgrade_itunes_artwork(item.get("artworkUrl100", ""), 1000)
        if not art:
            continue
        out.append({
            "source": f"itunes_{country}",
            "artist": str(item.get("artistName", "")).strip(),
            "title": str(item.get("trackName", "")).strip(),
            "album": str(item.get("collectionName", "")).strip(),
            "album_id": str(item.get("collectionId", "")),
            "duration": int((item.get("trackTimeMillis", 0) or 0) // 1000),
            "cover_url": art,
        })
    return out


def score_candidate(q_artist: str, q_title: str, orig_dur: float, cand: dict) -> float:
    a_sim = artist_similarity(q_artist, cand["artist"]) if q_artist else 0.5
    t_sim = similarity(q_title, cand["title"]) if q_title else 0.0

    # Duration agreement (very reliable for distinguishing versions/wrong songs)
    c_dur = float(cand.get("duration", 0) or 0)
    dur_score = 0.0
    if orig_dur > 10 and c_dur > 10:
        diff = abs(orig_dur - c_dur)
        if diff <= 8:
            dur_score = 0.20
        elif diff <= 20:
            dur_score = 0.12
        elif diff <= 40:
            dur_score = 0.04
        else:
            dur_score = -0.25
    else:
        dur_score = 0.08

    score = (0.40 * a_sim) + (0.40 * t_sim) + dur_score

    # Slight penalty for live/remix/karaoke/tribute unless query asks for them
    q_combined = f"{q_artist} {q_title}"
    c_combined = f"{cand['title']} {cand['album']}"
    if BAD_EDITION_RE.search(c_combined) and not BAD_EDITION_RE.search(q_combined):
        score -= 0.12

    # Slight bonus if Deezer/iTunes Arabic matches when query has Arabic
    if has_arabic(q_title) and has_arabic(cand["title"]):
        score += 0.03

    return round(max(0.0, min(1.0, score)), 3)


def find_best_match(q_artist: str, q_title: str, orig_dur: float, lang: str) -> dict | None:
    terms = []
    primary = f"{q_artist} {q_title}".strip()
    if primary:
        terms.append(primary)

    # Add Arabic/primary alias search term when available
    grp = artist_alias_group(q_artist)
    if grp:
        ar_name = grp[0]
        if ar_name not in q_artist and (lang in ("ar", "smart-ar") or has_arabic(q_title)):
            terms.append(f"{ar_name} {q_title}".strip())
        # Also try cleanest English alias if query used Arabic or unusual transliteration
        en_name = grp[1][0]
        if en_name.lower() not in q_artist.lower():
            terms.append(f"{en_name} {q_title}".strip())

    # Deduplicate search terms while preserving order
    seen_terms = set()
    unique_terms = []
    for t in terms:
        nt = t.lower().strip()
        if nt and nt not in seen_terms:
            seen_terms.add(nt)
            unique_terms.append(t)

    candidates = []
    seen_cand = set()
    prefer_ar = lang == "ar" or has_arabic(q_artist) or has_arabic(q_title) or grp is not None

    for term in unique_terms[:3]:
        results = search_deezer(term, limit=6)
        if prefer_ar:
            results += search_itunes(term, country="eg", lang="ar_sa", limit=6)
            results += search_itunes(term, country="us", limit=4)
        elif lang == "smart-ar":
            results += search_itunes(term, country="us", limit=6)
            results += search_itunes(term, country="eg", lang="ar_sa", limit=6)
        else:
            results += search_itunes(term, country="us", limit=6)
            results += search_itunes(term, country="eg", lang="ar_sa", limit=4)

        for c in results:
            key = (c["source"], c["artist"].lower(), c["title"].lower(), c["album_id"])
            if key not in seen_cand:
                seen_cand.add(key)
                c["score"] = score_candidate(q_artist, q_title, orig_dur, c)
                candidates.append(c)
        time.sleep(0.1)

    if not candidates:
        return None

    # Sort by score, breaking ties in favor of Arabic metadata when lang in ('ar', 'smart-ar')
    def sort_key(c: dict) -> tuple:
        ar_bonus = 1 if (lang in ("ar", "smart-ar") and has_arabic(c["title"])) else 0
        return (c["score"], ar_bonus, 1 if c["source"].startswith("deezer") else 0)

    candidates.sort(key=sort_key, reverse=True)
    best = candidates[0]

    # In smart-ar mode, if the best match looks Arabic (e.g. Arabic artist on Deezer with Latin title),
    # try to pull Arabic script artist/title from an iTunes EG Arabic candidate matching the same track/duration.
    if lang == "smart-ar" and not (has_arabic(best["artist"]) and has_arabic(best["title"])):
        arabic_hint = is_arabic_song(q_artist, q_title, best, check_remote=False)
        if arabic_hint:
            for c in candidates:
                if c.get("source") == "itunes_eg" and (has_arabic(c["title"]) or has_arabic(c["artist"])):
                    dur_ok = True
                    if best.get("duration") and c.get("duration"):
                        dur_ok = abs(best["duration"] - c["duration"]) <= 12
                    if dur_ok and c["score"] >= best["score"] - 0.18:
                        if has_arabic(c["artist"]):
                            best = dict(best)
                            best["artist"] = c["artist"]
                        if has_arabic(c["title"]):
                            best = dict(best)
                            best["title"] = c["title"]
                        break

    return best


def search_cover_candidates(query: str, lang: str = "smart-ar", limit: int = 8) -> list[dict]:
    """Search Deezer and Apple Music (EG/US) for cover art candidates (used by Web UI review)."""
    query = (query or "").strip()
    if not query:
        return []
    prefer_ar = lang == "ar" or has_arabic(query)
    raw = search_deezer(query, limit=limit)
    if prefer_ar:
        raw += search_itunes(query, country="eg", lang="ar_sa", limit=limit)
        raw += search_itunes(query, country="us", limit=max(4, limit // 2))
    else:
        raw += search_itunes(query, country="us", limit=limit)
        raw += search_itunes(query, country="eg", lang="ar_sa", limit=limit)

    deduped = []
    seen = set()
    for c in raw:
        key = (c.get("cover_url", ""), c.get("artist", "").lower(), c.get("title", "").lower())
        if not c.get("cover_url") or key in seen:
            continue
        seen.add(key)
        deduped.append({
            "source": c.get("source", ""),
            "artist": c.get("artist", ""),
            "title": c.get("title", ""),
            "album": c.get("album", ""),
            "duration": int(c.get("duration", 0) or 0),
            "cover_url": c.get("cover_url", ""),
        })
        if len(deduped) >= limit * 2:
            break
    return deduped


def list_target_mp3s(target: str) -> tuple[bool, str, list[str]]:
    target = os.path.abspath(target)
    if not os.path.exists(target):
        raise FileNotFoundError(f"Target path does not exist: {target}")
    if os.path.isfile(target):
        if not target.lower().endswith(".mp3"):
            raise ValueError(f"Target file is not an MP3: {target}")
        return False, os.path.dirname(target), [target]
    mp3s = sorted(
        os.path.join(target, f)
        for f in os.listdir(target)
        if f.lower().endswith(".mp3") and os.path.isfile(os.path.join(target, f))
    )
    if not mp3s:
        raise ValueError(f"No .mp3 files found in directory: {target}")
    return True, target, mp3s


def detect_album_poster(is_dir: bool, tracks: list[dict], explicit_url: str | None) -> dict:
    if not is_dir:
        return {"mode": "single_file", "url": "", "album": "", "status": "skipped"}
    if explicit_url:
        return {"mode": "explicit", "url": explicit_url, "album": "", "status": "ready"}

    matched = [t for t in tracks if t.get("confidence") == "HIGH" and t.get("cover_url")]
    if not matched:
        return {"mode": "none", "url": "", "album": "", "status": "no_high_confidence_matches"}

    counts = collections.Counter(t["cover_url"] for t in matched)
    top_url, top_count = counts.most_common(1)[0]
    ratio = top_count / len(matched)
    top_album = next((t.get("matched_album") or t.get("album", "") for t in matched if t["cover_url"] == top_url), "")

    # Single album if >=60% of matched tracks share the same official cover (and >=2 tracks or 1-track folder)
    if (len(matched) == 1 and ratio == 1.0) or (top_count >= 2 and ratio >= 0.60):
        return {
            "mode": "single_album",
            "url": top_url,
            "album": top_album,
            "matched_tracks": top_count,
            "total_matched": len(matched),
            "status": "ready",
        }
    return {
        "mode": "compilation",
        "url": "",
        "album": "",
        "unique_albums": len(counts),
        "total_matched": len(matched),
        "status": "needs_custom_or_manual",
    }


def build_manifest(target: str, args: argparse.Namespace) -> dict:
    is_dir, base_dir, mp3_paths = list_target_mp3s(target)
    tracks = []

    print(f"Scanning {len(mp3_paths)} MP3 file(s) in {target} ...")
    for idx, mp3_path in enumerate(mp3_paths, 1):
        fname = nfc(os.path.basename(mp3_path))
        info = read_mp3_info(mp3_path)
        q_artist, q_title = extract_query_hints(fname, info)

        best = find_best_match(q_artist, q_title, info["duration"], args.lang)
        if best and best["score"] >= CONFIDENCE_THRESHOLD:
            confidence = "HIGH"
        elif best:
            confidence = "LOW"
        else:
            confidence = "UNMATCHED"

        # Choose output artist/title based on --lang
        out_artist = q_artist
        out_title = q_title
        out_album = info["album"]
        cover_url = ""
        source = ""
        score = 0.0
        matched_album = ""
        track_is_arabic = is_arabic_song(q_artist, q_title, best, check_remote=(args.lang == "smart-ar" and not best))

        if best:
            score = best["score"]
            source = best["source"]
            matched_album = best["album"]
            if confidence == "HIGH" or args.allow_low_confidence:
                cover_url = best["cover_url"]
                if args.lang == "keep":
                    out_artist = info["artist"] or q_artist
                    out_title = info["title"] or q_title
                elif args.lang == "ar":
                    # Prefer Arabic candidate text if returned, else keep Arabic input or alias
                    out_artist = (
                        best["artist"] if has_arabic(best["artist"]) else preferred_artist_name(q_artist or best["artist"], "ar")
                    )
                    out_title = best["title"] if has_arabic(best["title"]) else (q_title if has_arabic(q_title) else best["title"])
                elif args.lang == "smart-ar":
                    if track_is_arabic:
                        out_artist = (
                            best["artist"]
                            if has_arabic(best["artist"])
                            else preferred_artist_name(q_artist or best["artist"], "ar")
                        )
                        out_title = (
                            best["title"]
                            if has_arabic(best["title"])
                            else (q_title if has_arabic(q_title) else best["title"])
                        )
                    else:
                        # Foreign track: keep official original artist & title
                        out_artist = best["artist"] or q_artist
                        out_title = best["title"] or q_title
                else:  # auto or en
                    out_artist = best["artist"] or q_artist
                    out_title = best["title"] or q_title
                if args.update_album or not out_album:
                    out_album = matched_album

        entry = {
            "source_file": fname,
            "duration": round(info["duration"], 2),
            "query_artist": q_artist,
            "query_title": q_title,
            "artist": out_artist,
            "title": out_title,
            "album": out_album,
            "matched_album": matched_album,
            "cover_url": cover_url,
            "crop": "",
            "source": source,
            "score": score,
            "confidence": confidence,
            "is_arabic": bool(track_is_arabic),
        }
        tracks.append(entry)
        tag = f"{confidence:9s}"
        print(f"  [{idx:2d}/{len(mp3_paths)}] {tag} ({score:.2f}) | {fname} -> {out_artist} - {out_title} [{matched_album or '-'}]")

    album_poster = detect_album_poster(is_dir, tracks, args.album_cover_url)
    if album_poster["mode"] == "compilation":
        print(
            f"\nNote: Multi-album compilation detected ({album_poster['unique_albums']} unique albums). "
            "Pass --album-cover-url or design a custom poster (e.g. cover.png)."
        )
    elif album_poster["status"] == "ready":
        print(f"\nAlbum poster ready ({album_poster['mode']}): {album_poster.get('album') or album_poster['url']}")

    return {
        "target": os.path.abspath(target),
        "is_dir": is_dir,
        "base_dir": base_dir,
        "album_poster": album_poster,
        "tracks": tracks,
    }


def download_image(url: str, dest: str, crop: str = "", min_res: int = 500, as_png: bool = False) -> tuple[int, int]:
    raw_dest = dest + ".raw"
    min_bytes = 2000 if min_res <= 200 else 5000
    min_processed_bytes = 2000 if min_res <= 200 else 10000

    if os.path.isfile(url):
        shutil.copy2(url, raw_dest)
        if os.path.getsize(raw_dest) < min_bytes:
            raise RuntimeError(f"Image too small ({os.path.getsize(raw_dest)} bytes)")
    else:
        last_err = None
        for attempt in range(1, 4):
            try:
                req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
                with urllib.request.urlopen(req, timeout=20) as resp:
                    data = resp.read()
                if len(data) < min_bytes:
                    raise RuntimeError(f"Image too small ({len(data)} bytes)")
                with open(raw_dest, "wb") as f:
                    f.write(data)
                break
            except Exception as e:
                last_err = e
                time.sleep(1.2 * attempt)
        else:
            raise RuntimeError(f"Failed to download {url}: {last_err}")

    try:
        raw_info = ffprobe_json(raw_dest)
        raw_streams = raw_info.get("streams", [])
        raw_codec = raw_streams[0].get("codec_name", "") if raw_streams else ""
        needs_convert = bool(crop) or as_png or raw_codec not in ("mjpeg", "png")

        if needs_convert:
            cmd = ["ffmpeg", "-y", "-v", "error", "-i", raw_dest]
            if crop:
                if crop == "square":
                    cmd += ["-vf", "crop=min(iw\\,ih):min(iw\\,ih)"]
                else:
                    cmd += ["-vf", f"crop={crop}"]
            if not as_png:
                cmd += ["-q:v", "2"]
            cmd.append(dest)
            proc = subprocess.run(cmd, capture_output=True, text=True)
            if proc.returncode != 0:
                raise RuntimeError(f"ffmpeg image processing failed: {proc.stderr.strip()}")
        else:
            os.replace(raw_dest, dest)
    finally:
        if os.path.exists(raw_dest):
            os.remove(raw_dest)

    size = os.path.getsize(dest)
    if size <= min_processed_bytes:
        raise RuntimeError(f"Processed image too small ({size} bytes): {dest}")
    info = ffprobe_json(dest)
    streams = info.get("streams", [])
    if not streams:
        raise RuntimeError(f"Invalid image (no streams): {dest}")
    s = streams[0]
    w = int(s.get("width", 0) or 0)
    h = int(s.get("height", 0) or 0)
    codec = s.get("codec_name", "")
    if codec not in ("mjpeg", "png"):
        raise RuntimeError(f"Unsupported cover codec '{codec}' for {url}")
    if w < min_res or h < min_res:
        raise RuntimeError(f"Cover too low-res ({w}x{h}, min {min_res}): {url}")
    return w, h


def apply_manifest(manifest: dict, args: argparse.Namespace, error_out: list[str] | None = None) -> int:
    target = os.path.abspath(args.target if args.target else manifest["target"])
    is_dir = os.path.isdir(target)
    base_dir = target if is_dir else os.path.dirname(target)
    covers_dir = os.path.abspath(args.covers_dir) if args.covers_dir else os.path.join(base_dir, "covers")

    # Map NFC filename -> real disk filename
    disk_files = [
        f for f in os.listdir(base_dir)
        if f.lower().endswith(".mp3") and os.path.isfile(os.path.join(base_dir, f))
    ]
    disk_map = {nfc(f): f for f in disk_files}

    tracks = manifest.get("tracks", [])
    if not tracks:
        print("No tracks in manifest.")
        return 1

    # Decide which tracks are actionable and pre-check filename collisions
    planned_ops = []
    seen_targets: set[str] = set()
    skipped = []
    for t in tracks:
        src_nfc = nfc(t["source_file"])
        if src_nfc not in disk_map:
            skipped.append((t["source_file"], "file not found on disk"))
            continue
        conf = t.get("confidence", "MANUAL")
        if conf in ("LOW", "UNMATCHED") and not args.allow_low_confidence and not t.get("cover_url"):
            skipped.append((t["source_file"], f"{conf} confidence (score={t.get('score', 0)})"))
            continue

        real_src_name = disk_map[src_nfc]
        old_stem = os.path.splitext(real_src_name)[0]
        artist = (t.get("artist") or "").strip()
        title = (t.get("title") or "").strip()
        album = (t.get("album") or "").strip()

        do_rename = (not args.no_rename) and (args.lang != "keep") and bool(artist or title)
        if do_rename:
            formatted = args.format.format(artist=artist, title=title, album=album).strip(" -")
            new_stem = sanitize_filename(formatted)
        else:
            new_stem = old_stem

        norm_target = nfc(new_stem.lower())
        if norm_target in seen_targets:
            # Disambiguate cleanly rather than colliding
            n = 2
            while nfc(f"{new_stem} ({n})".lower()) in seen_targets:
                n += 1
            new_stem = f"{new_stem} ({n})"
            norm_target = nfc(new_stem.lower())
        seen_targets.add(norm_target)

        planned_ops.append({
            "entry": t,
            "real_src_name": real_src_name,
            "old_stem": old_stem,
            "new_stem": new_stem,
            "artist": artist,
            "title": title,
            "album": album,
        })

    if not args.no_save_covers and any(op["entry"].get("cover_url") for op in planned_ops):
        os.makedirs(covers_dir, exist_ok=True)

    processed = 0
    errors = 0

    with tempfile.TemporaryDirectory(prefix="mp3_org_") as tmpdir:
        img_cache: dict[tuple[str, str], tuple[str, int, int]] = {}

        def get_cover(url: str, crop: str = "", as_png: bool = False) -> tuple[str, int, int]:
            ckey = (url, crop, as_png)
            if ckey in img_cache:
                return img_cache[ckey]
            ext = "png" if as_png else "jpg"
            dest = os.path.join(tmpdir, f"cover_{len(img_cache)}.{ext}")
            w, h = download_image(url, dest, crop=crop, min_res=args.min_res, as_png=as_png)
            img_cache[ckey] = (dest, w, h)
            return dest, w, h

        for op in planned_ops:
            t = op["entry"]
            old_mp3 = os.path.join(base_dir, op["real_src_name"])
            new_mp3 = os.path.join(base_dir, f"{op['new_stem']}.mp3")
            cover_url = (t.get("cover_url") or "").strip()
            crop = (t.get("crop") or "").strip()

            try:
                orig_info = read_mp3_info(old_mp3)
                orig_dur = orig_info["duration"]
                cover_path = None
                pic_dims = None

                if cover_url and (not args.no_embed or not args.no_save_covers):
                    cover_path, cw, ch = get_cover(cover_url, crop=crop, as_png=False)
                    pic_dims = (cw, ch)

                need_remux = (not args.no_embed and cover_path is not None) or (not args.no_tags and (op["artist"] or op["title"]))
                if need_remux:
                    tmp_out = os.path.join(tmpdir, "out.mp3")
                    if os.path.exists(tmp_out):
                        os.remove(tmp_out)

                    cmd = ["ffmpeg", "-y", "-v", "error", "-i", old_mp3]
                    if not args.no_embed and cover_path is not None:
                        cmd += ["-i", cover_path, "-map", "0:a:0", "-map", "1:v:0"]
                    else:
                        cmd += ["-map", "0:a:0"]
                        if orig_info["pics"]:
                            cmd += ["-map", "0:v:0"]
                    cmd += ["-map_metadata", "0"]

                    if not args.no_tags:
                        if op["title"]:
                            cmd += ["-metadata", f"title={op['title']}"]
                        if op["artist"]:
                            cmd += ["-metadata", f"artist={op['artist']}"]
                        if op["album"] and (args.update_album or not orig_info["album"]):
                            cmd += ["-metadata", f"album={op['album']}"]

                    cmd += ["-c:a", "copy"]
                    if (not args.no_embed and cover_path is not None) or orig_info["pics"]:
                        cmd += [
                            "-c:v",
                            "copy",
                            "-metadata:s:v",
                            "title=Album cover",
                            "-metadata:s:v",
                            "comment=Cover (front)",
                            "-disposition:v:0",
                            "attached_pic",
                        ]
                    cmd += ["-id3v2_version", "3", tmp_out]

                    proc = subprocess.run(cmd, capture_output=True, text=True)
                    if proc.returncode != 0:
                        raise RuntimeError(f"ffmpeg failed: {proc.stderr.strip()}")

                    # Verify temp output before touching original
                    check = read_mp3_info(tmp_out)
                    if check["audio_count"] != 1:
                        raise RuntimeError(f"Expected 1 audio stream, got {check['audio_count']}")
                    if abs(check["duration"] - orig_dur) > 0.5:
                        raise RuntimeError(f"Duration changed {orig_dur:.2f}s -> {check['duration']:.2f}s")
                    if not args.no_embed and cover_path is not None:
                        if len(check["pics"]) != 1:
                            raise RuntimeError(f"Expected 1 attached_pic, got {len(check['pics'])}")
                        p = check["pics"][0]
                        if p["width"] < args.min_res or p["height"] < args.min_res:
                            raise RuntimeError(f"Embedded pic too small: {p['width']}x{p['height']}")
                    if not args.no_tags:
                        if op["title"] and check["title"] != op["title"]:
                            raise RuntimeError(f"Title tag mismatch: '{check['title']}' != '{op['title']}'")
                        if op["artist"] and check["artist"] != op["artist"]:
                            raise RuntimeError(f"Artist tag mismatch: '{check['artist']}' != '{op['artist']}'")

                    # Atomic replace (with cross-device fallback)
                    try:
                        os.replace(tmp_out, new_mp3)
                    except OSError:
                        local_tmp = os.path.join(base_dir, ".tmp_mp3_org.mp3")
                        try:
                            shutil.copy2(tmp_out, local_tmp)
                            os.replace(local_tmp, new_mp3)
                        finally:
                            if os.path.exists(local_tmp):
                                os.remove(local_tmp)

                    if not os.path.exists(new_mp3) or os.path.getsize(new_mp3) <= 10000:
                        raise RuntimeError("Output MP3 missing or unexpectedly small")
                    if nfc(old_mp3) != nfc(new_mp3) and os.path.exists(old_mp3):
                        os.remove(old_mp3)
                elif nfc(old_mp3) != nfc(new_mp3):
                    os.replace(old_mp3, new_mp3)

                # Save per-song cover image
                if not args.no_save_covers and cover_path is not None:
                    dst_cov = os.path.join(covers_dir, f"{op['new_stem']}.jpg")
                    old_cov = os.path.join(covers_dir, f"{op['old_stem']}.jpg")
                    shutil.copy2(cover_path, dst_cov)
                    if nfc(old_cov) != nfc(dst_cov) and os.path.exists(old_cov):
                        os.remove(old_cov)

                processed += 1
                dims_str = f"{pic_dims[0]}x{pic_dims[1]}" if pic_dims else "no-new-cover"
                print(f"  OK   | {op['real_src_name']} -> {op['new_stem']}.mp3 ({dims_str})")
            except Exception as e:
                errors += 1
                msg = f"{op['real_src_name']}: {e}"
                if error_out is not None:
                    error_out.append(msg)
                print(f"  FAIL | {msg}")

        # Album poster for directory targets
        if is_dir and not args.no_album_cover:
            poster = manifest.get("album_poster", {}) or {}
            poster_url = args.album_cover_url or poster.get("url", "")
            if poster_url:
                try:
                    as_png = args.cover_format == "png"
                    p_tmp, pw, ph = get_cover(poster_url, crop="", as_png=as_png)
                    poster_out = os.path.join(base_dir, f"cover.{args.cover_format}")
                    shutil.copy2(p_tmp, poster_out)
                    print(f"  POSTER | Saved album poster: {poster_out} ({pw}x{ph})")
                except Exception as e:
                    errors += 1
                    msg = f"Album poster download failed: {e}"
                    if error_out is not None:
                        error_out.append(msg)
                    print(f"  FAIL   | {msg}")
            elif poster.get("mode") == "compilation":
                print(
                    "  POSTER | Compilation folder (multiple albums). "
                    "Pass --album-cover-url or design a custom cover.png."
                )

    print(f"\nSummary: processed={processed}, skipped={len(skipped)}, errors={errors}")
    if skipped:
        print("Skipped tracks:")
        for name, reason in skipped:
            print(f"  - {name}: {reason}")
    return 1 if errors else 0


def verify_target(target: str, min_res: int, covers_dir_opt: str | None) -> int:
    is_dir, base_dir, mp3_paths = list_target_mp3s(target)
    covers_dir = os.path.abspath(covers_dir_opt) if covers_dir_opt else os.path.join(base_dir, "covers")
    issues = []
    sizes: collections.Counter[str] = collections.Counter()

    for p in mp3_paths:
        fname = nfc(os.path.basename(p))
        info = read_mp3_info(p)
        if info["audio_count"] != 1:
            issues.append(f"{fname}: expected 1 audio stream, got {info['audio_count']}")
        if not info["artist"] or not info["title"]:
            issues.append(f"{fname}: missing artist/title tag (artist='{info['artist']}', title='{info['title']}')")
        if len(info["pics"]) != 1:
            issues.append(f"{fname}: expected 1 embedded cover, got {len(info['pics'])}")
        else:
            pic = info["pics"][0]
            dim = f"{pic['codec']} {pic['width']}x{pic['height']}"
            sizes[dim] += 1
            if pic["width"] < min_res or pic["height"] < min_res:
                issues.append(f"{fname}: low-res cover ({dim}, min {min_res})")

    print(f"Verified MP3 count: {len(mp3_paths)}")
    print(f"Embedded cover sizes: {dict(sizes)}")

    if os.path.isdir(covers_dir):
        mp3_stems = {nfc(os.path.splitext(os.path.basename(p))[0]) for p in mp3_paths}
        jpg_stems = {
            nfc(os.path.splitext(f)[0])
            for f in os.listdir(covers_dir)
            if f.lower().endswith((".jpg", ".jpeg", ".png"))
        }
        missing = sorted(mp3_stems - jpg_stems)
        extra = sorted(jpg_stems - mp3_stems) if is_dir else []
        print(f"covers/ check: {len(jpg_stems)} image(s), missing={len(missing)}, extra={len(extra)}")
        if missing:
            issues.append(f"covers/ missing images for: {missing}")
        if extra:
            issues.append(f"covers/ extra unmatched images: {extra}")

    if is_dir:
        found_posters = [n for n in ("cover.jpg", "cover.png") if os.path.isfile(os.path.join(base_dir, n))]
        if found_posters:
            for pn in found_posters:
                pp = os.path.join(base_dir, pn)
                pinfo = ffprobe_json(pp)
                s = (pinfo.get("streams") or [{}])[0]
                print(f"Album poster: {pn} ({s.get('codec_name')} {s.get('width')}x{s.get('height')})")
        else:
            print("Album poster: none found (cover.jpg / cover.png)")

    if issues:
        print(f"\nIssues ({len(issues)}):")
        for i in issues:
            print(f"  - {i}")
        return 1
    print("\nAll checks passed with 0 issues.")
    return 0


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Identify, rename, tag (ID3v2.3), embed high-res covers, and fetch album posters for MP3s."
    )
    parser.add_argument("target", help="Path to a single .mp3 file or a folder containing .mp3 files")
    parser.add_argument("--plan", metavar="FILE", help="Read-only lookup; save editable JSON plan to FILE")
    parser.add_argument("--apply", metavar="FILE", help="Apply a reviewed/edited JSON plan from FILE")
    parser.add_argument("--verify", action="store_true", help="Verify embedded covers, tags, covers/, and album poster")
    parser.add_argument("--lang", choices=("auto", "smart-ar", "ar", "en", "keep"), default="auto", help="Preferred metadata/filename language")
    parser.add_argument("--format", default="{artist} - {title}", help="Filename template (default: '{artist} - {title}')")
    parser.add_argument("--no-rename", action="store_true", help="Keep original MP3 filenames")
    parser.add_argument("--no-tags", action="store_true", help="Do not update artist/title ID3 tags")
    parser.add_argument("--update-album", action="store_true", help="Overwrite existing album tag with matched album name")
    parser.add_argument("--no-embed", action="store_true", help="Do not embed cover art inside MP3s")
    parser.add_argument("--no-save-covers", action="store_true", help="Do not save separate per-song JPGs in covers/")
    parser.add_argument("--covers-dir", help="Custom folder for per-song cover images")
    parser.add_argument("--no-album-cover", action="store_true", help="Skip fetching album poster for folders")
    parser.add_argument("--album-cover-url", help="Explicit URL for full album poster")
    parser.add_argument("--cover-format", choices=("jpg", "png"), default="jpg", help="Album poster image format")
    parser.add_argument("--allow-low-confidence", action="store_true", help="Auto-apply low-confidence matches too")
    parser.add_argument("--min-res", type=int, default=500, help="Minimum cover width/height in pixels (default: 500)")
    return parser.parse_args()


def main() -> None:
    args = parse_args()

    if args.verify:
        sys.exit(verify_target(args.target, args.min_res, args.covers_dir))

    if args.apply:
        with open(args.apply, "r", encoding="utf-8") as f:
            manifest = json.load(f)
        sys.exit(apply_manifest(manifest, args))

    manifest = build_manifest(args.target, args)
    if args.plan:
        os.makedirs(os.path.dirname(os.path.abspath(args.plan)), exist_ok=True)
        with open(args.plan, "w", encoding="utf-8") as f:
            json.dump(manifest, f, ensure_ascii=False, indent=2)
        print(f"\nSaved reviewable plan to: {args.plan}")
        return

    sys.exit(apply_manifest(manifest, args))


if __name__ == "__main__":
    main()
