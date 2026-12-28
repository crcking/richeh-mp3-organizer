---
name: mp3-organizer
description: >-
  Identify, verify, rename (Arabic or English), tag (ID3v2.3), and embed high-resolution
  official album cover artwork into single MP3 files or full album/compilation folders,
  save per-song covers in a covers/ folder, and fetch or design an album poster (cover.jpg/cover.png).
  Use when the user asks to organize MP3 songs, fix song names or Arabic titles, fetch/embed
  album covers or posters, or clean up a music folder.
---

# MP3 Organizer

Organizes single MP3 files or full album/compilation folders using [mp3_organizer.py](./scripts/mp3_organizer.py) (zero pip dependencies; uses Python 3 standard library + `ffmpeg` / `ffprobe`).

## 1. Quick Clarification (when unspecified)

Before modifying files, confirm if unclear:
- **Language:** Arabic (`--lang ar`), English/official (`--lang en` / `auto`), or keep existing names (`--lang keep`).
- **Outputs:** Embed inside MP3s + save separate `covers/` folder (both enabled by default) + album poster (`cover.jpg` / `cover.png`) for folders.
- **Format:** Default filename template is `{artist} - {title}.mp3`.

## 2. Recommended Workflow (Plan → Review → Apply → Verify)

1. **Scan & build a reviewable plan (read-only):**
   ```bash
   python3 scripts/mp3_organizer.py "<target>" --plan /tmp/mp3_plan.json --lang ar
   ```
   - Supports a single `.mp3` file or a directory of `.mp3` files.
   - Queries Deezer + Apple Music (EG/Arabic and US stores) and scores artist, title, duration, and edition.

2. **Review `/tmp/mp3_plan.json`:**
   - Check every `LOW` or `UNMATCHED` track (common for Franco-Arabic 90s tracks or compilation rips where ID3 artist is the producer/arranger).
   - Verify exact artist, album, and track duration via web search when needed.
   - When `--lang ar` is requested, translate/correct transliterated `artist` and `title` fields into clean Arabic directly inside `/tmp/mp3_plan.json`.
   - For rare releases missing on Deezer/Apple Music (e.g., official YouTube Art Tracks), set `cover_url` manually and optionally set `"crop": "720:720:280:0"` to center-crop `1280×720` `maxresdefault.jpg` into a square cover. Visually inspect any cropped image before applying.

3. **Apply the reviewed plan:**
   ```bash
   python3 scripts/mp3_organizer.py "<target>" --apply /tmp/mp3_plan.json
   ```
   - Remuxes losslessly (`-c:a copy`, `-c:v copy`, `ID3v2.3`), strips duplicate old artwork streams, embeds the single high-res cover, updates `title`/`artist` tags, saves per-song JPGs in `covers/`, and renames files safely.
   - Preserves existing `album` tag by default (pass `--update-album` to overwrite).

4. **Album poster (folders only):**
   - **Single album** (`>= 60%` of matched tracks share one album cover): `--apply` automatically downloads the official `1000×1000` poster to `<folder>/cover.jpg` (or `cover.png` with `--cover-format png`).
   - **Compilation / mixed albums** (`album_poster.mode == "compilation"` or user requests a custom redesign): invoke the `image-generator` subagent to design a `1:1` square poster, visually inspect all Arabic/English text at high resolution with `read_file` (checking hamza, dots, glyph connections, no watermarks), convert to PNG via `sips -s format png` if needed, and save to `<folder>/cover.png`.

5. **Verify the result:**
   ```bash
   python3 scripts/mp3_organizer.py "<target>" --verify
   ```
   - Confirm exit code `0`, exactly 1 high-res `attached_pic` per MP3, valid `artist`/`title` tags, `1-to-1` `covers/` match, and album poster dimensions (for folders).

## 3. Fast One-Shot Mode

For clean, standard albums or single tracks where high-confidence API matching is sufficient:
```bash
python3 scripts/mp3_organizer.py "<target>" --lang auto
```
Low-confidence tracks are skipped by default (never blindly tagged with wrong covers) and listed in the summary.

## 4. Safety Rules

- Always keep audio lossless (`-c:a copy`) and tag with `ID3v2.3` for macOS Finder / Apple Music / car stereo compatibility.
- Always normalize macOS APFS filenames with Unicode `NFC`.
- Never delete an original MP3 until the verified remuxed output exists on disk.
- Do not modify unrelated files (such as `.xlsx` index files or existing custom `cover.png` unless requested).
