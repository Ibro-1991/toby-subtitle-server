import os
import re
from urllib.parse import urlencode, urljoin, urlparse

from dotenv import load_dotenv

load_dotenv()
import requests
from flask import Flask, Response, abort, jsonify, request, send_from_directory, stream_with_context
from subdl_provider import find_arabic_subtitle

app = Flask(__name__)
APP_DIR = os.path.dirname(os.path.abspath(__file__))
# Files of the TOBY TV web app (also used by the webOS TV package).
TOBY_WEB_FILES = {"index.html", "filmes-series-2.m3u8"}
API_BASE = "https://api.opensubtitles.com/api/v1"
USER_AGENT = "TOBY-TV/1.1 (Arabic subtitle service)"


@app.after_request
def add_cors_headers(response):
    # Allows the TOBY web player (PC browser / Android WebView) to call this server.
    response.headers["Access-Control-Allow-Origin"] = "*"
    response.headers["Access-Control-Allow-Methods"] = "GET, OPTIONS"
    response.headers["Access-Control-Allow-Headers"] = "Content-Type, Accept"
    response.headers["Access-Control-Max-Age"] = "86400"
    return response

def api_headers():
    key = os.environ.get("OPENSUBTITLES_API_KEY", "").strip()
    if not key:
        raise RuntimeError("OPENSUBTITLES_API_KEY is not configured")
    return {"Api-Key": key, "User-Agent": USER_AGENT, "Accept": "application/json"}

def contains_arabic(text):
    # Reject incorrectly tagged Portuguese/English/etc. subtitle files.
    arabic_letters = sum(1 for ch in text if "\u0600" <= ch <= "\u06ff")
    letters = sum(1 for ch in text if ch.isalpha())
    return arabic_letters >= 8 and (letters == 0 or arabic_letters / letters >= 0.15)

@app.get("/health")
def health():
    return jsonify({"status": "ok", "service": "TOBY Arabic subtitle server"})

@app.get("/toby")
@app.get("/toby/")
def toby_app():
    return send_from_directory(APP_DIR, "index.html")

@app.get("/toby/<path:filename>")
def toby_asset(filename):
    if filename not in TOBY_WEB_FILES:
        abort(404)
    return send_from_directory(APP_DIR, filename)

STREAM_UA = "VLC/3.0.18 LibVLC/3.0.18"


def stream_proxy_url(target, ua="", referer=""):
    query = {"url": target}
    if ua:
        query["ua"] = ua
    if referer:
        query["ref"] = referer
    return "/stream?" + urlencode(query)


def rewrite_playlist(text, base_url, ua="", referer=""):
    out = []
    for line in text.splitlines():
        s = line.strip()
        if not s:
            out.append(line)
            continue
        if s.startswith("#"):
            def repl(match):
                absolute = urljoin(base_url, match.group(1))
                return 'URI="' + stream_proxy_url(absolute, ua, referer) + '"'
            out.append(re.sub(r'URI="([^"]+)"', repl, line))
        else:
            out.append(stream_proxy_url(urljoin(base_url, s), ua, referer))
    return "\n".join(out) + "\n"


@app.get("/stream")
def stream():
    """HTTPS proxy for IPTV/movie streams (the TV and web players run on https)."""
    target = (request.args.get("url") or "").strip()
    parsed = urlparse(target)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        abort(400)
    ua_arg = (request.args.get("ua") or "").strip()
    referer = (request.args.get("ref") or "").strip()
    headers = {"User-Agent": ua_arg or STREAM_UA, "Accept": "*/*"}
    if referer:
        headers["Referer"] = referer
    range_header = request.headers.get("Range")
    if range_header:
        headers["Range"] = range_header
    try:
        upstream = requests.get(target, headers=headers, stream=True, timeout=(10, 45), allow_redirects=True)
    except requests.RequestException:
        abort(502)
    ctype = (upstream.headers.get("Content-Type") or "").lower()
    path = urlparse(upstream.url or target).path.lower()
    is_playlist = ("mpegurl" in ctype) or path.endswith(".m3u8") or path.endswith(".m3u")
    if is_playlist and upstream.status_code < 400:
        text = upstream.content.decode("utf-8", "replace")
        upstream.close()
        body = rewrite_playlist(text, upstream.url or target, ua_arg, referer)
        response = Response(body, status=upstream.status_code, content_type="application/vnd.apple.mpegurl")
        response.headers["Cache-Control"] = "no-store"
        return response
    passthrough = {}
    for name in ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges"):
        value = upstream.headers.get(name)
        if value:
            passthrough[name] = value

    def generate():
        try:
            for chunk in upstream.iter_content(chunk_size=64 * 1024):
                if chunk:
                    yield chunk
        finally:
            upstream.close()

    return Response(stream_with_context(generate()), status=upstream.status_code, headers=passthrough)


@app.get("/subtitle")
def subtitle():
    query = (request.args.get("query") or "").strip()
    year = (request.args.get("year") or "").strip()
    if year.isdigit() and len(year) == 4:
        query = f"{query} {year}"
    if len(query) < 2 or len(query) > 180:
        return jsonify({"error": "invalid_query"}), 400
    try:
        headers = api_headers()
        search = requests.get(
            API_BASE + "/subtitles",
            params={"languages": "ar", "query": query},
            headers=headers, timeout=18
        )
        if search.status_code != 200:
            return jsonify({"error": "subtitle_search_failed", "upstream_status": search.status_code}), 502

        entries = (search.json() or {}).get("data") or []
        selected_file = None
        selected_attrs = None

        # Never trust the search filter alone: verify the language field on every result.
        for entry in entries[:30]:
            attrs = entry.get("attributes") or {}
            lang = str(attrs.get("language") or "").lower()
            if lang not in ("ar", "ara", "arabic"):
                continue
            for item in (attrs.get("files") or []):
                if item.get("file_id"):
                    selected_attrs, selected_file = attrs, item
                    break
            if selected_file:
                break

        if not selected_file:
            fallback = find_arabic_subtitle(query)
            if fallback:
                return jsonify({"found": True, "format": fallback["format"],
                                "content": fallback["content"], "language": "ar",
                                "source": fallback["source"]})
            return jsonify({"found": False, "reason": "no_verified_arabic_subtitle"}), 404

        download = requests.post(
            API_BASE + "/download",
            json={"file_id": selected_file["file_id"], "sub_format": "srt"},
            headers={**headers, "Content-Type": "application/json"},
            timeout=18
        )
        if download.status_code != 200:
            fallback = find_arabic_subtitle(query)
            if fallback:
                return jsonify({"found": True, "format": fallback["format"],
                                "content": fallback["content"], "language": "ar",
                                "source": fallback["source"]})
            return jsonify({"error": "subtitle_download_failed", "upstream_status": download.status_code}), 502

        link = (download.json() or {}).get("link")
        if not link:
            return jsonify({"error": "missing_download_link"}), 502
        file_response = requests.get(link, timeout=25)
        file_response.raise_for_status()
        content = file_response.content.decode("utf-8-sig", errors="replace")
        if "-->" not in content or not contains_arabic(content):
            return jsonify({"found": False, "reason": "subtitle_content_not_arabic"}), 404
        if len(content.encode("utf-8")) > 5 * 1024 * 1024:
            return jsonify({"error": "subtitle_too_large"}), 502

        return jsonify({
            "found": True,
            "format": "srt",
            "content": content,
            "release": selected_attrs.get("release", ""),
            "language": "ar"
        })
    except RuntimeError as exc:
        return jsonify({"error": str(exc)}), 503
    except requests.RequestException:
        return jsonify({"error": "upstream_unavailable"}), 502
    except Exception:
        app.logger.exception("Subtitle request failed")
        return jsonify({"error": "internal_error"}), 500

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "10000")))
