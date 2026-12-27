"""SubDL fallback provider. API key is read only from server environment."""
import os
import requests

BASE = "https://api.subdl.com/api/v1"

def find_arabic_subtitle(title):
    key = os.environ.get("SUBDL_API_KEY", "").strip()
    if not key:
        return None
    # SubDL API v1 uses api_key and film_name query parameters.
    response = requests.get(
        BASE + "/subtitles",
        params={"api_key": key, "film_name": title, "type": "movie", "languages": "AR"},
        timeout=20,
    )
    if response.status_code != 200:
        return None
    payload = response.json() or {}
    for item in payload.get("subtitles", [])[:20]:
        lang = str(item.get("lang") or item.get("language") or "").lower()
        if lang not in ("ar", "ara", "arabic"):
            continue
        # The API may return a direct subtitle URL or an identifier for a download.
        url = item.get("url") or item.get("download_url")
        if not url:
            continue
        if url.startswith("/"):
            url = "https://api.subdl.com" + url
        file_response = requests.get(url, timeout=25)
        if file_response.status_code != 200:
            continue
        content = file_response.content.decode("utf-8-sig", errors="replace")
        arabic = sum(1 for ch in content if "\u0600" <= ch <= "\u06ff")
        letters = sum(1 for ch in content if ch.isalpha())
        if "-->" in content and arabic >= 8 and (not letters or arabic / letters >= .15):
            fmt = "vtt" if content.lstrip().startswith("WEBVTT") else "srt"
            return {"content": content, "format": fmt, "source": "SubDL"}
    return None
