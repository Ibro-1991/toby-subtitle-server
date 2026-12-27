import os
import re
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlencode, urljoin, urlparse

from dotenv import load_dotenv

load_dotenv()
import requests
from flask import Flask, Response, abort, jsonify, request, send_from_directory, stream_with_context
from subdl_provider import find_subtitle

app = Flask(__name__)
APP_DIR = os.path.dirname(os.path.abspath(__file__))
# Files of the TOBY TV web app (also used by the webOS TV package).
TOBY_WEB_FILES = {"index.html", "filmes-series-2.m3u8"}
API_BASE = "https://api.opensubtitles.com/api/v1"
USER_AGENT = "TOBY-TV/1.2 (Arabic subtitle service)"
BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")


@app.after_request
def add_cors_headers(response):
    # Allows the TOBY web player (PC browser / Android WebView) to call this server.
    response.headers["Access-Control-Allow-Origin"] = "*"
    response.headers["Access-Control-Allow-Methods"] = "GET, OPTIONS"
    response.headers["Access-Control-Allow-Headers"] = "Content-Type, Accept"
    response.headers["Access-Control-Max-Age"] = "86400"
    # The TV and PC app load the live page; never let the browser show a stale UI.
    if request.path.startswith("/toby"):
        response.headers["Cache-Control"] = "no-cache"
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
    return jsonify({
        "status": "ok",
        "service": "TOBY Arabic subtitle server",
        "translator": "ai" if AI_API_KEY else "google-neural",
    })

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


# ===== Subtitle search helpers =====

LANG_ALIASES = {
    "ara": "ar", "arabic": "ar", "eng": "en", "english": "en", "fre": "fr", "fra": "fr",
    "french": "fr", "por": "pt", "portuguese": "pt", "pob": "pt-br", "spa": "es",
    "spanish": "es", "ger": "de", "deu": "de", "german": "de", "ita": "it", "italian": "it",
    "tur": "tr", "turkish": "tr", "rus": "ru", "russian": "ru", "pol": "pl", "polish": "pl",
    "dut": "nl", "nld": "nl", "dutch": "nl", "swe": "sv", "swedish": "sv", "dan": "da",
    "danish": "da", "nor": "no", "norwegian": "no", "fin": "fi", "finnish": "fi",
    "gre": "el", "ell": "el", "greek": "el", "heb": "he", "hebrew": "he", "ind": "id",
    "indonesian": "id", "hin": "hi", "hindi": "hi", "urd": "ur", "urdu": "ur", "per": "fa",
    "fas": "fa", "persian": "fa", "chi": "zh", "zho": "zh", "chinese": "zh", "jpn": "ja",
    "japanese": "ja", "kor": "ko", "korean": "ko", "cze": "cs", "ces": "cs", "czech": "cs",
    "hun": "hu", "hungarian": "hu", "rum": "ro", "ron": "ro", "romanian": "ro", "ukr": "uk",
    "ukrainian": "uk", "vie": "vi", "vietnamese": "vi", "tha": "th", "thai": "th",
    "bul": "bg", "bulgarian": "bg", "slo": "sk", "slk": "sk", "slv": "sl", "cat": "ca",
}
# Order of preference when we must translate a subtitle to Arabic.
SOURCE_LANG_ORDER = ["en", "fr", "es", "pt", "pt-br", "de", "it", "tr", "ru", "zh", "ja",
                     "ko", "hi", "ur", "fa", "id", "nl", "sv", "da", "no", "fi", "pl",
                     "cs", "hu", "ro", "el", "he", "uk", "vi", "th", "bg", "sk", "sl",
                     "ca", "hr", "sr"]
RELEASE_WORDS = re.compile(
    r"\b(4k|1080p|720p|480p|hd|sd|fhd|uhd|dublado|legendado|dub|sub|web[- ]?dl|bluray|"
    r"blu[- ]?ray|hdrip|brrip|dvdrip|x264|x265|h264|h265|hevc|aac|ac3|remux|hdr)\b", re.I)


def norm_lang(value):
    v = str(value or "").strip().lower()
    if not v:
        return ""
    if v in LANG_ALIASES:
        return LANG_ALIASES[v]
    base = v.split("-")[0]
    return LANG_ALIASES.get(base, base or v)


def source_lang_rank(lang):
    code = norm_lang(lang)
    if code in SOURCE_LANG_ORDER:
        return SOURCE_LANG_ORDER.index(code)
    return len(SOURCE_LANG_ORDER)


def clean_query(raw):
    """Strip release tags from a library title and extract the year."""
    text = str(raw or "").strip()
    year = ""
    m = re.search(r"[\(\[]\s*((?:19|20)\d{2})\s*[\)\]]", text)
    if m:
        year = m.group(1)
    t = re.sub(r"\[[^\]]*\]", " ", text)
    t = re.sub(r"\([^()]*\)", " ", t)
    t = RELEASE_WORDS.sub(" ", t)
    t = t.replace(".", " ").replace("_", " ")
    t = re.sub(r"\s+", " ", t).strip(" -–—|:")
    if not year:
        m = re.search(r"(?:^|[\s\-–—|:(])((?:19|20)\d{2})(?=$|[\s\-–—|:)])", t)
        if m:
            candidate = m.group(1)
            rest = (t[:m.start()] + " " + t[m.end():]).strip(" -–—|:")
            # Keep number titles such as "1917" unchanged.
            if len(rest) >= 2:
                year = candidate
                t = re.sub(r"\s+", " ", rest)
    if len(t) < 2:
        t = re.sub(r"[\[\]()]", " ", text).replace(".", " ").replace("_", " ").strip()
        t = re.sub(r"\s+", " ", t)
    t = t.strip()
    if year and t == year:
        year = ""
    return t[:180], year


def _os_search(query, year, languages=None):
    params = {"query": query}
    if year:
        params["year"] = year
    if languages:
        params["languages"] = languages
    r = requests.get(API_BASE + "/subtitles", params=params, headers=api_headers(), timeout=18)
    if r.status_code != 200:
        return None, r.status_code
    return (r.json() or {}).get("data") or [], 200


def _os_download(file_id, headers):
    try:
        d = requests.post(
            API_BASE + "/download",
            json={"file_id": file_id, "sub_format": "srt"},
            headers={**headers, "Content-Type": "application/json"},
            timeout=18,
        )
        if d.status_code != 200:
            return None
        link = (d.json() or {}).get("link")
        if not link:
            return None
        f = requests.get(link, timeout=25)
        if f.status_code != 200:
            return None
    except (requests.RequestException, ValueError):
        return None
    content = f.content.decode("utf-8-sig", errors="replace")
    if "-->" not in content:
        return None
    return content


STOP_WORDS = {"the", "a", "an", "le", "la", "les", "un", "une", "des", "de", "du", "el",
              "los", "las", "o", "os", "as", "der", "die", "das", "ein", "eine", "et", "and",
              "of", "y", "al"}


def _norm_title(text):
    s = unicodedata.normalize("NFKD", str(text or ""))
    s = "".join(ch for ch in s if not unicodedata.combining(ch)).lower()
    s = re.sub(r"[^a-z0-9\u0600-\u06ff]+", " ", s)
    return " ".join(s.split())


def title_tokens(text):
    return [t for t in _norm_title(text).split() if len(t) >= 2 and t not in STOP_WORDS]


def _is_relevant(query_tokens, attrs):
    """Reject subtitles of other films (OpenSubtitles search is not exact)."""
    if not query_tokens:
        return True
    fd = (attrs or {}).get("feature_details") or {}
    title_tokens_list = []
    for value in (fd.get("title"), fd.get("original_title"), fd.get("movie_name")):
        title_tokens_list.extend(title_tokens(value))
    release_text = " ".join(str((attrs or {}).get(k) or "") for k in ("release", "release_group"))
    candidate = set(title_tokens_list) | set(title_tokens(release_text))
    if not candidate:
        # No title data in the result: cannot judge, keep it.
        return True
    haystack = " " + _norm_title(texts_for_match(attrs)) + " "
    matched = [t for t in query_tokens if t in candidate or (" " + t + " ") in haystack]
    if len(matched) / len(query_tokens) >= 0.6:
        return True
    title_set = set(title_tokens_list)
    return bool(title_set) and title_set.issubset(set(query_tokens))


def texts_for_match(attrs):
    fd = (attrs or {}).get("feature_details") or {}
    parts = [fd.get("title"), fd.get("original_title"), fd.get("movie_name"),
             (attrs or {}).get("release"), (attrs or {}).get("release_group")]
    return " ".join(str(p) for p in parts if p)


def _candidates(entries, arabic, query_tokens=None):
    out = []
    for entry in (entries or [])[:80]:
        attrs = entry.get("attributes") or {}
        lang = norm_lang(attrs.get("language"))
        if arabic != (lang == "ar"):
            continue
        if query_tokens and not _is_relevant(query_tokens, attrs):
            continue
        files = [f for f in (attrs.get("files") or []) if f.get("file_id")]
        if not files:
            continue
        rank = 0 if arabic else source_lang_rank(lang)
        score = int(attrs.get("download_count") or 0)
        out.append((rank, -score, files[0]["file_id"], attrs, lang))
    out.sort(key=lambda c: (c[0], c[1]))
    return out


# ===== Translate a non-Arabic subtitle to Arabic (free Google endpoint) =====

TRANSLATE_URL = "https://clients5.google.com/translate_a/t"
# Optional AI translator (any OpenAI-compatible API). When AI_API_KEY is set,
# subtitles are translated with the AI model first; Google neural translation is the fallback.
AI_API_KEY = os.environ.get("AI_API_KEY", "").strip()
AI_BASE_URL = (os.environ.get("AI_BASE_URL", "").strip() or "https://api.openai.com/v1").rstrip("/")
AI_MODEL = (os.environ.get("AI_MODEL", "").strip() or "gpt-4o-mini")
_SRT_TIME_RE = re.compile(r"-->\s*\d{1,2}:\d{2}")
_ARABIC_CHAR_RE = re.compile(r"[\u0600-\u06ff]")


def split_cues(content):
    text = content.replace("\r\n", "\n").replace("\r", "\n").strip()
    cues = []
    for block in re.split(r"\n[ \t]*\n", text):
        lines = [ln.strip() for ln in block.split("\n")]
        timing_at = next((i for i, ln in enumerate(lines) if "-->" in ln), -1)
        if timing_at < 0:
            cues.append({"head": [ln for ln in lines if ln], "text": None})
            continue
        head = [ln for ln in lines[:timing_at + 1] if ln]
        cue_text = " ".join(ln for ln in lines[timing_at + 1:] if ln)
        cues.append({"head": head, "text": cue_text})
    return cues


def _needs_translation(text):
    if not text or _ARABIC_CHAR_RE.search(text):
        return False
    return sum(1 for ch in text if ch.isalpha()) >= 2


def _google_chunk(texts, timeout=15):
    """Translate one block of cue lines with Google neural translation."""
    joined = "\n".join(texts)
    try:
        r = requests.post(
            TRANSLATE_URL,
            params={"client": "dict-chrome-ex", "sl": "auto", "tl": "ar"},
            data={"q": joined},
            headers={"User-Agent": BROWSER_UA},
            timeout=timeout,
        )
        if r.status_code != 200:
            return None
        data = r.json()
    except (requests.RequestException, ValueError):
        return None
    if not (isinstance(data, list) and data and isinstance(data[0], list) and data[0]):
        return None
    out = data[0][0]
    if not isinstance(out, str):
        return None
    parts = [p.strip() for p in out.split("\n")]
    if len(parts) != len(texts):
        return None
    return parts


def _ai_chunk(texts, timeout=45):
    """Translate one block of cue lines with an AI model. Returns None if unavailable."""
    if not AI_API_KEY:
        return None
    numbered = "\n".join("%d| %s" % (i + 1, t) for i, t in enumerate(texts))
    system = (
        "You are a professional subtitle translator. Translate every numbered line to natural, "
        "modern Arabic suitable for subtitles. Keep names and numbers. Do not add explanations. "
        "Answer ONLY with lines formatted exactly as 'number| Arabic translation', one line "
        "for each input line, in the same order."
    )
    try:
        r = requests.post(
            AI_BASE_URL + "/chat/completions",
            json={
                "model": AI_MODEL,
                "temperature": 0.2,
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": numbered},
                ],
            },
            headers={"Authorization": "Bearer " + AI_API_KEY, "Content-Type": "application/json"},
            timeout=timeout,
        )
        if r.status_code != 200:
            return None
        payload = r.json() or {}
        content = ((payload.get("choices") or [{}])[0].get("message") or {}).get("content", "")
    except (requests.RequestException, ValueError, IndexError, AttributeError):
        return None
    found = {}
    for line in str(content).splitlines():
        line = line.strip().strip("*#- ")
        if "|" not in line:
            continue
        head, body = line.split("|", 1)
        head = head.strip().strip(".)")
        if head.isdigit():
            idx = int(head)
            if 1 <= idx <= len(texts) and body.strip():
                found[idx] = body.strip()
    if len(found) != len(texts):
        return None
    return [found[i + 1] for i in range(len(texts))]


def _translate_chunk(texts, timeout=15):
    """Translate one block of cue lines. Returns a list with the same length or None."""
    if AI_API_KEY:
        out = _ai_chunk(texts)
        if out is not None:
            return out
    return _google_chunk(texts, timeout)


def translate_texts_to_arabic(texts):
    todo = [i for i, s in enumerate(texts) if _needs_translation(s)]
    if not todo:
        return list(texts) if texts else []
    batches, idxs, chunk, size = [], [], [], 0
    for i in todo:
        piece = texts[i][:1200]
        if chunk and (size + len(piece) > 1700 or len(chunk) >= 28):
            batches.append((idxs, chunk))
            idxs, chunk, size = [], [], 0
        chunk.append(piece)
        idxs.append(i)
        size += len(piece) + 1
    if chunk:
        batches.append((idxs, chunk))

    results = list(texts)
    done = 0

    def translate_pieces(pieces, depth=0):
        out = _translate_chunk(pieces)
        if out is not None:
            return out
        if len(pieces) == 1 or depth >= 6:
            return [None] * len(pieces)
        mid = len(pieces) // 2
        return translate_pieces(pieces[:mid], depth + 1) + translate_pieces(pieces[mid:], depth + 1)

    def run(batch):
        ids, pieces = batch
        return ids, translate_pieces(pieces)

    with ThreadPoolExecutor(max_workers=5) as pool:
        for ids, out in pool.map(run, batches):
            for i, val in zip(ids, out):
                if val:
                    results[i] = val
                    done += 1
    if done == 0 or done < len(todo) * 0.5:
        return None
    return results


def translate_subtitle_to_arabic(content):
    """Translate a whole SRT/VTT subtitle to Arabic. Timings stay unchanged."""
    cues = split_cues(content)
    positions = [i for i, c in enumerate(cues) if c["text"]]
    texts = [cues[i]["text"] for i in positions]
    if not texts:
        return None
    translated = translate_texts_to_arabic(texts)
    if translated is None:
        return None
    translated_by_pos = dict(zip(positions, translated))
    parts = []
    for i, cue in enumerate(cues):
        if cue["text"] is None:
            if cue["head"]:
                parts.append("\n".join(cue["head"]))
            continue
        text = translated_by_pos.get(i) or ""
        lines = list(cue["head"]) + ([text] if text else [])
        if lines:
            parts.append("\n".join(lines))
    out = "\n\n".join(parts) + "\n"
    if "-->" not in out or not contains_arabic(out):
        return None
    return out


# ===== Subtitle result cache =====
_SUB_CACHE = {}
_SUB_CACHE_LOCK = threading.Lock()
_SUB_CACHE_TTL = 6 * 3600
_SUB_CACHE_MAX = 60


def _cache_get(key):
    with _SUB_CACHE_LOCK:
        hit = _SUB_CACHE.get(key)
        if not hit:
            return None
        if time.time() - hit[0] > _SUB_CACHE_TTL:
            _SUB_CACHE.pop(key, None)
            return None
        return hit[1]


def _cache_put(key, value):
    with _SUB_CACHE_LOCK:
        if len(_SUB_CACHE) >= _SUB_CACHE_MAX:
            oldest = min(_SUB_CACHE, key=lambda k: _SUB_CACHE[k][0])
            _SUB_CACHE.pop(oldest, None)
        _SUB_CACHE[key] = (time.time(), value)


def _arabic_result(content, attrs, source=None):
    result = {
        "found": True,
        "format": "srt",
        "content": content,
        "language": "ar",
        "release": (attrs or {}).get("release", ""),
    }
    if source:
        result["source"] = source
    return result


@app.get("/subtitle")
def subtitle():
    raw_query = (request.args.get("query") or "").strip()
    query, extracted_year = clean_query(raw_query)
    year = (request.args.get("year") or "").strip()
    if not (year.isdigit() and len(year) == 4):
        year = extracted_year
    if year and query == year:
        year = ""
    if len(query) < 2 or len(query) > 180:
        return jsonify({"error": "invalid_query"}), 400
    cache_key = query.lower() + "|" + year
    cached = _cache_get(cache_key)
    if cached:
        return jsonify(cached)
    try:
        headers = api_headers()
        searches = [(query, year), (query, "")] if year else [(query, "")]
        query_tokens = title_tokens(query)
        upstream_error = None

        # 1) Arabic subtitle from OpenSubtitles.
        entries = []
        for q, y in searches:
            found, status = _os_search(q, y, "ar")
            if found is None:
                upstream_error = status
                continue
            if found:
                entries = found
                break
        for _rank, _score, file_id, attrs, _lang in _candidates(entries, True, query_tokens):
            content = _os_download(file_id, headers)
            if content and contains_arabic(content):
                result = _arabic_result(content, attrs)
                _cache_put(cache_key, result)
                return jsonify(result)

        # 2) Arabic subtitle from SubDL.
        sub = find_subtitle(query, languages="AR")
        if sub and contains_arabic(sub["content"]):
            result = {"found": True, "format": sub["format"], "content": sub["content"],
                      "language": "ar", "source": sub["source"]}
            _cache_put(cache_key, result)
            return jsonify(result)

        # 3) Any language from OpenSubtitles, translated to Arabic.
        for q, y in searches:
            found, status = _os_search(q, y, None)
            if found is None:
                upstream_error = status
                continue
            tried = 0
            for _rank, _score, file_id, attrs, lang in _candidates(found, False, query_tokens):
                if tried >= 2:
                    break
                tried += 1
                content = _os_download(file_id, headers)
                if not content:
                    continue
                if contains_arabic(content):
                    result = _arabic_result(content, attrs)
                    _cache_put(cache_key, result)
                    return jsonify(result)
                if len(content) > 400000:
                    continue
                translated = translate_subtitle_to_arabic(content)
                if translated:
                    result = _arabic_result(translated, attrs)
                    result["translated"] = True
                    result["source_language"] = lang
                    _cache_put(cache_key, result)
                    return jsonify(result)

        # 4) Any language from SubDL, translated to Arabic.
        sub = find_subtitle(query, languages=None)
        if sub and sub.get("content") and len(sub["content"]) <= 400000:
            if contains_arabic(sub["content"]):
                result = {"found": True, "format": sub["format"], "content": sub["content"],
                          "language": "ar", "source": sub["source"]}
            else:
                translated = translate_subtitle_to_arabic(sub["content"])
                result = None
                if translated:
                    result = {"found": True, "format": "srt", "content": translated,
                              "language": "ar", "source": sub["source"], "translated": True,
                              "source_language": sub.get("language", "")}
            if result:
                _cache_put(cache_key, result)
                return jsonify(result)

        if upstream_error and upstream_error != 404:
            return jsonify({"error": "subtitle_search_failed", "upstream_status": upstream_error}), 502
        return jsonify({"found": False, "reason": "no_subtitle_found"}), 404
    except RuntimeError as exc:
        return jsonify({"error": str(exc)}), 503
    except requests.RequestException:
        return jsonify({"error": "upstream_unavailable"}), 502
    except Exception:
        app.logger.exception("Subtitle request failed")
        return jsonify({"error": "internal_error"}), 500

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "10000")))
