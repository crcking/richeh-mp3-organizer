"""Optional Gemini REST API resolver for tricky Arabic/Franco-Arabic song metadata."""

from __future__ import annotations

import json
import logging
import re
import urllib.error
import urllib.request
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_GEMINI_MODEL = "gemini-flash-latest"
FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL | re.IGNORECASE)
JSON_OBJ_RE = re.compile(r"\{.*\}", re.DOTALL)
EXCLUDED_MODEL_RE = re.compile(
    r"(embedding|imagen|veo|tts|audio|live|robotics|computer-use|image-generation|aqa|bisheng)",
    re.IGNORECASE,
)


def _normalize_model(model: str | None) -> str:
    m = (model or "").strip()
    if m.startswith("models/"):
        m = m[len("models/"):]
    return m or DEFAULT_GEMINI_MODEL


def _extract_http_error_message(err: urllib.error.HTTPError) -> str:
    try:
        raw = err.read().decode("utf-8", errors="replace")
        data = json.loads(raw)
        msg = ((data.get("error") or {}).get("message") or "").strip()
        if msg:
            return f"HTTP {err.code}: {msg}"
    except Exception:
        pass
    return f"HTTP {err.code}: {err.reason}"


def _model_priority_key(name: str) -> tuple:
    low = name.lower()
    if low == "gemini-flash-latest":
        return (0, 0, low)
    # Match newest gemini-X.Y-flash (non-preview/exp preferred slightly if tied)
    m = re.match(r"^gemini-(\d+)(?:\.(\d+))?-flash(?:-(.+))?$", low)
    if m:
        major = int(m.group(1))
        minor = int(m.group(2) or 0)
        suffix = m.group(3) or ""
        is_lite = 1 if "lite" in suffix else 0
        is_preview = 1 if any(x in suffix for x in ("preview", "exp")) else 0
        return (1, is_lite, is_preview, -major, -minor, low)
    if "flash" in low:
        return (2, 0, low)
    if low.startswith("gemini-"):
        return (3, 0, low)
    return (4, 0, low)


def list_available_models(api_key: str, timeout: int = 15) -> list[str]:
    """Return sorted active Gemini models supporting generateContent."""
    if not api_key:
        return []
    url = f"https://generativelanguage.googleapis.com/v1beta/models?key={api_key}"
    req = urllib.request.Request(url, method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    models: list[str] = []
    for item in data.get("models") or []:
        methods = item.get("supportedGenerationMethods") or []
        if "generateContent" not in methods:
            continue
        name = _normalize_model(item.get("name", ""))
        if not name or not name.lower().startswith("gemini"):
            continue
        if EXCLUDED_MODEL_RE.search(name):
            continue
        models.append(name)
    unique = sorted(set(models), key=_model_priority_key)
    return unique


def pick_best_flash_model(models: list[str]) -> str:
    """Select the highest-priority active Flash model from list_available_models()."""
    if not models:
        return ""
    return sorted(models, key=_model_priority_key)[0]


def extract_json_object(text: str) -> dict[str, Any] | None:
    if not text:
        return None
    raw = text.strip()
    m = FENCE_RE.search(raw)
    if m:
        raw = m.group(1).strip()
    else:
        m2 = JSON_OBJ_RE.search(raw)
        if m2:
            raw = m2.group(0).strip()
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _call_gemini(prompt: str, api_key: str, model: str, timeout: int = 20) -> str:
    clean_model = _normalize_model(model)
    url = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"{clean_model}:generateContent?key={api_key}"
    )
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0.1,
            "responseMimeType": "application/json",
        },
    }
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    candidates = data.get("candidates") or []
    if not candidates:
        return ""
    parts = (candidates[0].get("content") or {}).get("parts") or []
    return "".join(str(p.get("text", "")) for p in parts).strip()


def resolve_track_metadata(
    raw_filename: str,
    info: dict[str, Any],
    current_entry: dict[str, Any],
    lang: str,
    api_key: str,
    model: str = DEFAULT_GEMINI_MODEL,
) -> dict[str, Any] | None:
    """Ask Gemini to clean artist/title and detect Arabic vs foreign track.

    Returns dict {"is_arabic": bool, "artist": str, "title": str, "search_query": str}
    or None on missing key / API error / malformed response.
    """
    if not api_key:
        return None

    context = {
        "filename": raw_filename,
        "id3_artist": info.get("artist", ""),
        "id3_title": info.get("title", ""),
        "id3_album": info.get("album", ""),
        "duration_seconds": round(float(info.get("duration", 0) or 0), 1),
        "current_guess_artist": current_entry.get("artist", ""),
        "current_guess_title": current_entry.get("title", ""),
        "current_confidence": current_entry.get("confidence", ""),
        "requested_mode": lang,
    }

    prompt = (
        "You are a music metadata expert specializing in both Arabic (including 90s Franco-Arabic, "
        "Egyptian/Levantine/Gulf pop, and messy YouTube titles) and international music.\n"
        "Analyze the track information below and return ONLY valid JSON with these exact keys:\n"
        '{"is_arabic": boolean, "artist": "string", "title": "string", "search_query": "string"}\n\n'
        "Strict rules:\n"
        "1. Determine if the song is Arabic (sung in Arabic / by an Arabic artist, even if written in Franco-Arabic or Latin letters).\n"
        "2. Remove YouTube noise like (Official Video), [Lyrics], HD, 4K, أغنية, فيديو كليب, حصرياً, etc.\n"
        "3. If requested_mode is 'smart-ar' or 'ar':\n"
        "   - If is_arabic is true: write `artist` and `title` in clean, accurate Arabic script.\n"
        "   - If is_arabic is false (foreign song) and requested_mode is 'smart-ar': keep `artist` and `title` "
        "in their official original language (NEVER translate foreign songs into Arabic).\n"
        "4. If requested_mode is 'en': write `artist` and `title` in standard Latin/English official spelling.\n"
        "5. `search_query` should be the cleanest query to find this song on Deezer/Apple Music.\n"
        "6. If you are truly unsure of the song, return empty strings for artist/title.\n\n"
        f"Track info:\n{json.dumps(context, ensure_ascii=False)}"
    )

    clean_model = _normalize_model(model)
    try:
        try:
            text = _call_gemini(prompt, api_key=api_key, model=clean_model)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                models = list_available_models(api_key)
                fallback = pick_best_flash_model(models)
                if fallback and fallback != clean_model:
                    logger.warning(
                        "Gemini model '%s' returned 404; retrying with '%s'",
                        clean_model,
                        fallback,
                    )
                    text = _call_gemini(prompt, api_key=api_key, model=fallback)
                else:
                    raise
            else:
                raise

        parsed = extract_json_object(text)
        if not parsed:
            return None
        artist = str(parsed.get("artist") or "").strip()
        title = str(parsed.get("title") or "").strip()
        search_query = str(parsed.get("search_query") or f"{artist} {title}").strip()
        is_arabic = bool(parsed.get("is_arabic", False))
        if not artist and not title:
            return None
        return {
            "is_arabic": is_arabic,
            "artist": artist,
            "title": title,
            "search_query": search_query,
        }
    except urllib.error.HTTPError as e:
        logger.warning("Gemini API HTTP error: %s", _extract_http_error_message(e))
        return None
    except Exception as e:
        logger.warning("Gemini API resolver failed: %s", e)
        return None


def test_gemini_connection(api_key: str, model: str = DEFAULT_GEMINI_MODEL) -> dict[str, Any]:
    clean_model = _normalize_model(model)
    if not api_key:
        return {
            "ok": False,
            "message": "مفتاح Gemini API غير موجود",
            "resolved_model": clean_model,
            "available_models": [],
        }

    test_prompt = 'Return ONLY this JSON: {"status": "ok"}'
    try:
        text = _call_gemini(test_prompt, api_key=api_key, model=clean_model, timeout=15)
        parsed = extract_json_object(text)
        available: list[str] = []
        try:
            available = list_available_models(api_key, timeout=10)
        except Exception:
            pass
        if parsed and parsed.get("status") == "ok":
            msg = f"الاتصال ناجح مع النموذج {clean_model}"
        else:
            msg = f"تم الاستلام من النموذج {clean_model}: {text[:80]}"
        return {
            "ok": True,
            "message": msg,
            "resolved_model": clean_model,
            "available_models": available,
        }
    except urllib.error.HTTPError as e:
        if e.code == 404:
            try:
                available = list_available_models(api_key, timeout=15)
            except urllib.error.HTTPError as list_err:
                return {
                    "ok": False,
                    "message": _extract_http_error_message(list_err),
                    "resolved_model": clean_model,
                    "available_models": [],
                }
            except Exception as list_err:
                return {
                    "ok": False,
                    "message": f"{_extract_http_error_message(e)} (تعذر جلب قائمة النماذج: {list_err})",
                    "resolved_model": clean_model,
                    "available_models": [],
                }

            best = pick_best_flash_model(available)
            if best and best != clean_model:
                try:
                    _call_gemini(test_prompt, api_key=api_key, model=best, timeout=15)
                    return {
                        "ok": True,
                        "message": f"الاتصال ناجح! تم التحويل تلقائياً للنموذج المتاح: {best} (اضغط حفظ الإعدادات لتثبيته)",
                        "resolved_model": best,
                        "available_models": available,
                    }
                except urllib.error.HTTPError as retry_err:
                    return {
                        "ok": False,
                        "message": _extract_http_error_message(retry_err),
                        "resolved_model": best,
                        "available_models": available,
                    }
                except Exception as retry_err:
                    return {
                        "ok": False,
                        "message": f"فشل الاتصال بالنموذج البديل {best}: {retry_err}",
                        "resolved_model": best,
                        "available_models": available,
                    }

            return {
                "ok": False,
                "message": _extract_http_error_message(e),
                "resolved_model": clean_model,
                "available_models": available,
            }
        return {
            "ok": False,
            "message": _extract_http_error_message(e),
            "resolved_model": clean_model,
            "available_models": [],
        }
    except Exception as e:
        return {
            "ok": False,
            "message": f"فشل الاتصال: {e}",
            "resolved_model": clean_model,
            "available_models": [],
        }
