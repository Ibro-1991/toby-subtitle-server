"""SubDL fallback provider. API key is read only from server environment."""
import io
import os
import zipfile

import requests

BASE = "https://api.subdl.com/api/v1"


def _extract_subtitle(raw):
    """Return subtitle text from a plain file or from a ZIP archive."""
    if raw[:2] == b"PK":
        try:
            with zipfile.ZipFile(io.BytesIO(raw)) as archive:
                for name in archive.namelist():
                    if name.lower().endswith((".srt", ".vtt")):
                        return archive.read(name).decode("utf-8-sig", errors="replace")
        except (zipfile.BadZipFile, KeyError, OSError):
            return ""
        return ""
    return raw.decode("utf-8-sig", errors="replace")


def find_subtitle(title, languages=None):
    """Find a subtitle on SubDL. languages="AR" for Arabic, None for any language."""
    key = os.environ.get("SUBDL_API_KEY", "").strip()
    if not key or not title:
        return None
    params = {"api_key": key, "film_name": title, "type": "movie"}
    if languages:
        params["languages"] = languages
    try:
        response = requests.get(BASE + "/subtitles", params=params, timeout=20)
        if response.status_code != 200:
            return None
        payload = response.json() or {}
    except (requests.RequestException, ValueError):
        return None
    for item in (payload.get("subtitles") or [])[:20]:
        lang = str(item.get("lang") or item.get("language") or "").lower()
        if languages and lang not in ("ar", "ara", "arabic"):
            continue
        url = item.get("url") or item.get("download_url")
        if not url:
            continue
        if url.startswith("/"):
            url = "https://api.subdl.com" + url
        try:
            file_response = requests.get(url, timeout=25)
        except requests.RequestException:
            continue
        if file_response.status_code != 200:
            continue
        content = _extract_subtitle(file_response.content)
        if "-->" not in content:
            continue
        arabic = sum(1 for ch in content if "\u0600" <= ch <= "\u06ff")
        letters = sum(1 for ch in content if ch.isalpha())
        if languages and not (arabic >= 8 and (not letters or arabic / letters >= 0.15)):
            continue
        if letters < 2:
            continue
        fmt = "vtt" if content.lstrip().startswith("WEBVTT") else "srt"
        return {"content": content, "format": fmt, "source": "SubDL", "language": lang or "und"}
    return None


def find_arabic_subtitle(title):
    return find_subtitle(title, languages="AR")
