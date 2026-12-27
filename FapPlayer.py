from flask import Flask, jsonify, request, render_template_string, Response, stream_with_context, redirect
import requests
import re
import os
import json
import time
import logging
from functools import lru_cache
from urllib.parse import urljoin, urlparse, quote

app = Flask(__name__)
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

BASE_URL = "https://faphouse2.com"
EMAIL = os.environ.get("EMAIL", "")
PASSWORD = os.environ.get("PASSWORD", "")
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)


class FaphouseClient:
    def __init__(self):
        self.session = None
        self.logged_in = False
        self.session_created = False

    def ensure_session(self):
        if not self.session or not self.logged_in:
            self.session = requests.Session()
            self.session.headers.update({
                "User-Agent": UA,
                "Accept": "text/html,application/xhtml+xml,application/json,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.5",
                "DNT": "1",
                "Connection": "keep-alive",
                "Upgrade-Insecure-Requests": "1",
            })
            self.login()
        return self.session

    def login(self):
        if not EMAIL or not PASSWORD:
            logger.warning("EMAIL/PASSWORD env missing")
            return False
        logger.info("Logging in")
        try:
            self.session.get(BASE_URL, timeout=8)
            payload = {
                "login": EMAIL,
                "password": PASSWORD,
                "rememberMe": "1",
                "recaptcha": "",
                "trackingParamsBag": (
                    "eyJwcm9tb19pZCI6IiIsInZpZGVvX2lkIjpudWxsLCJzdHVkaW9faWQiOm51bGws"
                    "InByb2R1Y2VyX2lkIjpudWxsLCJvcmllbnRhdGlvbiI6InN0cmFpZ2h0IiwibWxfcGFnZSI6Im1haW5fcGFnZSIs"
                    "Im1sX3BhZ2VfdmFsdWVfaWQiOm51bGwsIm1sX3BhZ2VfdmFsdWUiOm51bGwsIm1sX3BhZ2VfbnVtYmVyIjpudWxs"
                    "LCJtbF9yZWZfcGFnZV92YWx1ZV9pZCI6bnVsbCwibWxfcmVmX3BhZ2VfdmFsdWUiOiIiLCJtbF9yZWZfcGFnZV9udW1i"
                    "ZXIiOm51bGwsIm1sX3JlZl9wYWdlIjoiZGlyZWN0In0="
                ),
            }
            r = self.session.post(
                f"{BASE_URL}/api/auth/signin",
                json=payload,
                headers={
                    "User-Agent": UA,
                    "Accept": "application/json, text/plain, */*",
                    "Content-Type": "application/json",
                    "Origin": BASE_URL,
                    "Referer": f"{BASE_URL}/",
                },
                timeout=8,
            )
            if r.status_code == 200:
                try:
                    data = r.json()
                    if data.get("success") or data.get("data"):
                        self.logged_in = True
                        self.session_created = True
                        logger.info("Login successful")
                        return True
                except Exception:
                    pass
            if len(self.session.cookies) > 0:
                self.logged_in = True
                self.session_created = True
                logger.info("Login successful (cookies)")
                return True
        except Exception as e:
            logger.error(f"Login error: {e}")
        self.logged_in = False
        return False

    def _extract_m3u8(self, html):
        if not html:
            return None
        html = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", html)
        patterns = [
            r'https?://[^\s"\'<>]+\.m3u8[^\s"\'<>]*',
            r'//[^\s"\'<>]+\.m3u8[^\s"\'<>]*',
            r'src\s*=\s*["\']([^"\']+\.m3u8[^"\']*)["\']',
            r'href\s*=\s*["\']([^"\']+\.m3u8[^"\']*)["\']',
            r'file\s*:\s*["\']([^"\']+\.m3u8[^"\']*)["\']',
            r'url\s*:\s*["\']([^"\']+\.m3u8[^"\']*)["\']',
            r'source\s*:\s*["\']([^"\']+\.m3u8[^"\']*)["\']',
        ]
        found = []
        for pattern in patterns:
            for match in re.findall(pattern, html, re.I | re.S):
                u = match[0] if isinstance(match, tuple) else match
                u = u.strip().split('"')[0].split("'")[0]
                u = u.replace("\\/", "/").replace("\\u0026", "&").replace("&amp;", "&")
                if u.startswith("//"):
                    u = "https:" + u
                if u.startswith("http") and ".m3u8" in u:
                    found.append(u)
        seen = set()
        for u in found:
            if u not in seen:
                seen.add(u)
                return u
        return None

    @lru_cache(maxsize=100)
    def get_m3u8_url(self, video_url):
        video_url = video_url.split("#")[0]
        session = self.ensure_session()
        headers = {
            "User-Agent": UA,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.5",
            "Referer": BASE_URL + "/",
            "DNT": "1",
            "Connection": "keep-alive",
            "Upgrade-Insecure-Requests": "1",
        }
        try:
            r = session.get(video_url, headers=headers, timeout=12)
            if r.status_code == 200:
                m3u8 = self._extract_m3u8(r.text)
                if m3u8:
                    return m3u8
        except Exception as e:
            logger.warning(f"Session fetch failed: {e}")
        try:
            r = requests.get(video_url, headers=headers, timeout=12)
            if r.status_code == 200:
                m3u8 = self._extract_m3u8(r.text)
                if m3u8:
                    return m3u8
        except Exception as e:
            logger.warning(f"Guest fetch failed: {e}")
        return None


client = FaphouseClient()

# ---------------- URL safety + proxy helpers ----------------
def _safe_url(url):
    try:
        p = urlparse(url)
        if p.scheme not in ("http", "https"):
            return False
        host = (p.hostname or "").lower()
        if not host or host == "localhost":
            return False
        for prefix in ("127.", "10.", "192.168.", "169.254.", "0."):
            if host.startswith(prefix):
                return False
        if host.startswith("172."):
            try:
                if 16 <= int(host.split(".")[1]) <= 31:
                    return False
            except Exception:
                pass
        return True
    except Exception:
        return False


def _proxy_url(u):
    return "/proxy?url=" + quote(u, safe="")


def _img_url(u):
    return "/img?url=" + quote(u, safe="")


def _norm_url(v):
    if not v or not isinstance(v, str):
        return None
    v = v.strip()
    if v.startswith("//"):
        v = "https:" + v
    elif v.startswith("/"):
        v = BASE_URL + v
    if not v.startswith("http"):
        return None
    return v


def _norm_thumb(t):
    if isinstance(t, dict):
        t = t.get("src") or t.get("url") or t.get("href") or t.get("main") or t.get("poster") or ""
    if not isinstance(t, str):
        return ""
    t = t.strip()
    if not t:
        return ""
    if t.startswith("//"):
        return "https:" + t
    if t.startswith("/"):
        return BASE_URL + t
    if t.startswith("http"):
        return t
    return ""


# ---------------- JSON / HTML listing extraction ----------------
def _collect_items(obj, out, depth=0):
    if depth > 10 or len(out) >= 80:
        return
    if isinstance(obj, dict):
        title = obj.get("title") or obj.get("name") or obj.get("video_title")
        url = obj.get("url") or obj.get("link") or obj.get("permalink") or obj.get("href")
        slug = obj.get("slug")
        vid = obj.get("id") or obj.get("video_id")
        thumb = (
            obj.get("preview") or obj.get("thumb") or obj.get("thumbnail")
            or obj.get("image") or obj.get("cover") or obj.get("poster")
            or obj.get("preview_url")
        )
        if isinstance(url, dict):
            url = url.get("href") or url.get("url")
        if title and (url or slug or vid):
            vurl = None
            if isinstance(url, str) and "/videos/" in url:
                vurl = _norm_url(url)
            elif isinstance(url, str) and url.startswith("/"):
                vurl = _norm_url(url)
            elif slug:
                vurl = _norm_url(f"/videos/{slug}")
            elif vid:
                vurl = _norm_url(f"/videos/{vid}")
            if vurl and "/videos/" in vurl:
                out.append({
                    "title": str(title).strip()[:160],
                    "url": vurl,
                    "thumb": _norm_thumb(thumb),
                })
        for v in obj.values():
            _collect_items(v, out, depth + 1)
    elif isinstance(obj, list):
        for v in obj:
            _collect_items(v, out, depth + 1)


def _items_from_html(html):
    out = []
    for m in re.finditer(r'<script[^>]*type="application/ld\+json"[^>]*>(.*?)</script>', html, re.S | re.I):
        try:
            _collect_items(json.loads(m.group(1)), out)
        except Exception:
            pass
    for m in re.finditer(r'<script[^>]*id="__NEXT_DATA__"[^>]*>(.*?)</script>', html, re.S | re.I):
        try:
            _collect_items(json.loads(m.group(1)), out)
        except Exception:
            pass
    for m in re.finditer(r'<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', html, re.S | re.I):
        tag, href, inner = m.group(0), m.group(1), m.group(2)
        if "/videos/" not in href:
            continue
        img = re.search(r'<img[^>]+(?:data-src|data-lazy-src|src)="([^"]+)"', inner, re.I)
        t = re.search(r'title="([^"]+)"', tag, re.I)
        title = t.group(1) if t else re.sub(r"<[^>]+>", " ", inner).strip()
        vurl = _norm_url(href)
        if not vurl:
            continue
        out.append({
            "title": title[:160],
            "url": vurl,
            "thumb": _norm_thumb(img.group(1) if img else ""),
        })
    return out


def _dedupe(items):
    seen = set()
    out = []
    for it in items:
        u = it.get("url")
        if not u or u in seen:
            continue
        seen.add(u)
        out.append(it)
        if len(out) >= 60:
            break
    return out


_CARD_CACHE = {}
_CARD_TTL = 120


def get_cards(kind, q=None, page=1):
    key = (kind, q or "", page)
    now = time.time()
    hit = _CARD_CACHE.get(key)
    if hit and now - hit[0] < _CARD_TTL:
        return hit[1]

    session = client.ensure_session()
    p = max(1, int(page or 1))

    if kind == "search":
        qq = quote(q or "")
        api_paths = [
            f"/api/search?q={qq}&page={p}",
            f"/api/search/videos?q={qq}&page={p}",
            f"/api/videos?search={qq}&page={p}",
            f"/api/videos?q={qq}&page={p}",
        ]
        html_paths = [
            f"/search/videos?q={qq}&page={p}",
            f"/search?q={qq}&page={p}",
        ]
    else:
        api_paths = [
            f"/api/videos?page={p}",
            f"/api/videos/new?page={p}",
            f"/api/videos/latest?page={p}",
            f"/api/videos?sort=new&page={p}",
        ]
        html_paths = [
            f"/videos?page={p}",
            f"/?page={p}",
        ]

    for path in api_paths:
        try:
            r = session.get(BASE_URL + path, timeout=8, headers={"Accept": "application/json"})
            if r.status_code != 200:
                continue
            try:
                data = r.json()
            except Exception:
                continue
            items = []
            _collect_items(data, items)
            items = _dedupe(items)
            if len(items) >= 3:
                _CARD_CACHE[key] = (time.time(), items)
                return items
        except Exception:
            continue

    for path in html_paths:
        try:
            r = session.get(BASE_URL + path, timeout=10)
            if r.status_code != 200:
                continue
            items = _dedupe(_items_from_html(r.text))
            if items:
                _CARD_CACHE[key] = (time.time(), items)
                return items
        except Exception:
            continue

    return []


# ---------------- m3u8 rewrite + proxy ----------------
_URI_RE = re.compile(r'URI="([^"]+)"')


def _rewrite_m3u8(text, base_url):
    out = []
    for line in text.splitlines():
        s = line.strip()
        if not s:
            out.append(line)
            continue
        if s.startswith("#"):
            def repl(m):
                return 'URI="' + _proxy_url(urljoin(base_url, m.group(1))) + '"'
            out.append(_URI_RE.sub(repl, line))
        else:
            out.append(_proxy_url(urljoin(base_url, s)))
    return "\n".join(out) + "\n"


# ---------------- templates ----------------
BASE_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{{ title }}</title>
<style>
:root{--bg:#0b0b0f;--card:#15151c;--fg:#ececf1;--muted:#9a9aa8;--accent:#f5b50a}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);
font:15px/1.4 system-ui,Segoe UI,Roboto,sans-serif}
header{display:flex;gap:16px;align-items:center;padding:14px 22px;
border-bottom:1px solid #22222c;position:sticky;top:0;
background:rgba(11,11,15,.92);backdrop-filter:blur(8px);z-index:9}
header .logo{color:var(--accent);font-weight:800;font-size:22px;text-decoration:none;letter-spacing:.5px}
form.search{display:flex;flex:1;gap:8px;max-width:640px}
form.search input{flex:1;background:#191922;border:1px solid #2a2a36;
color:var(--fg);padding:10px 14px;border-radius:8px;outline:none}
form.search input:focus{border-color:var(--accent)}
form.search button{background:var(--accent);color:#111;border:0;
padding:10px 18px;border-radius:8px;font-weight:700;cursor:pointer}
main{padding:22px;max-width:1400px;margin:0 auto}
h1{font-size:20px;font-weight:700;margin:0 0 18px}
.grid{display:grid;gap:16px;grid-template-columns:repeat(auto-fill,minmax(230px,1fr))}
.card{background:var(--card);border-radius:10px;overflow:hidden;
text-decoration:none;color:inherit;display:block;transition:transform .12s,box-shadow .12s}
.card:hover{transform:translateY(-3px);box-shadow:0 6px 22px rgba(0,0,0,.5)}
.card .thumb{width:100%;aspect-ratio:16/9;background:#222;display:block;object-fit:cover}
.card .ph{width:100%;aspect-ratio:16/9;background:#1c1c26;display:flex;
align-items:center;justify-content:center;color:#555;font-size:12px}
.card .t{padding:10px 12px;font-size:13px;font-weight:600;line-height:1.3;
display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
.pager{display:flex;gap:12px;justify-content:center;margin:30px 0}
.pager a{color:var(--accent);text-decoration:none;padding:9px 16px;
border:1px solid #2a2a36;border-radius:8px;font-weight:600}
.pager a:hover{border-color:var(--accent)}
.empty{color:var(--muted);padding:60px 0;text-align:center}
.player{max-width:1100px;margin:0 auto}
.player video{width:100%;background:#000;border-radius:10px;display:block}
.meta{color:var(--muted);font-size:13px;margin-top:10px;word-break:break-all}
.back{color:var(--accent);text-decoration:none;font-size:14px;display:inline-block;margin-bottom:14px}
</style>
</head>
<body>
<header>
  <a class="logo" href="/">FapWatch</a>
  <form class="search" action="/search" method="get">
    <input name="q" placeholder="Search videos..." value="{{ q or '' }}">
    <button type="submit">Search</button>
  </form>
</header>
<main>{{ body|safe }}</main>
</body>
</html>"""

GRID_BODY = """
<h1>{{ heading }}</h1>
{% if cards %}
<div class="grid">
{% for c in cards %}
  <a class="card" href="/video?url={{ c.url|urlencode }}">
    {% if c.thumb %}
      <img class="thumb" loading="lazy" src="{{ c.thumb_proxy }}" alt="">
    {% else %}
      <div class="ph">no preview</div>
    {% endif %}
    <div class="t">{{ c.title }}</div>
  </a>
{% endfor %}
</div>
<div class="pager">
  {% if page > 1 %}<a href="{{ prev_link }}">← Previous</a>{% endif %}
  {% if cards|length >= 15 %}<a href="{{ next_link }}">Next →</a>{% endif %}
</div>
{% else %}
<div class="empty">No videos loaded. Login check koro: <a style="color:var(--accent)" href="/api/status">/api/status</a></div>
{% endif %}
"""

PLAYER_BODY = """
<div class="player">
  <a class="back" href="javascript:history.back()">← Back</a>
  <video id="v" controls playsinline autoplay></video>
  <div class="meta">{{ video_url }}</div>
</div>
<script src="https://cdn.jsdelivr.net/npm/hls.js@1"></script>
<script>
const src = {{ proxy_src|tojson }};
const video = document.getElementById("v");
if (window.Hls && Hls.isSupported()) {
  const hls = new Hls({ maxBufferLength: 30 });
  hls.loadSource(src);
  hls.attachMedia(video);
  hls.on(Hls.Events.MANIFEST_PARSED, () => { video.play().catch(() => {}); });
} else {
  video.src = src;
  video.play().catch(() => {});
}
</script>
"""

ERROR_BODY = """
<div class="empty">
  <h2 style="color:#ececf1">{{ message }}</h2>
  <p><a class="back" href="/">← Home</a></p>
</div>
"""


def render(title, body, q=None):
    return render_template_string(BASE_HTML, title=title, body=body, q=q)


def render_grid(title, heading, cards, q, page, base):
    for c in cards:
        c["thumb_proxy"] = _img_url(c["thumb"]) if c.get("thumb") else ""
    sep = "&" if "?" in base else "?"
    prev_link = f"{base}{sep}page={page - 1}" if page > 1 else "#"
    next_link = f"{base}{sep}page={page + 1}"
    body = render_template_string(
        GRID_BODY,
        heading=heading, cards=cards, page=page,
        prev_link=prev_link, next_link=next_link,
    )
    return render(title, body, q=q)


# ---------------- routes ----------------
@app.route("/")
def index():
    page = request.args.get("page", 1, type=int)
    try:
        cards = get_cards("home", page=page)
    except Exception as e:
        logger.error(f"Home error: {e}")
        cards = []
    return render_grid("FapWatch — Home", "Latest videos", cards, None, page, "/")


@app.route("/search")
def search():
    q = (request.args.get("q") or "").strip()
    page = request.args.get("page", 1, type=int)
    if not q:
        return redirect("/")
    try:
        cards = get_cards("search", q=q, page=page)
    except Exception as e:
        logger.error(f"Search error: {e}")
        cards = []
    base = f"/search?q={quote(q)}"
    return render_grid(f"Search: {q}", f"Results for “{q}”", cards, q, page, base)


@app.route("/video")
def video():
    video_url = (request.args.get("url") or "").strip()
    if not video_url:
        return render("Error", render_template_string(ERROR_BODY, message="No URL")), 400
    video_url = video_url.split("#")[0]
    try:
        m3u8 = client.get_m3u8_url(video_url)
        if not m3u8:
            return render("Error", render_template_string(
                ERROR_BODY, message="Could not find stream for this video")), 404
        body = render_template_string(
            PLAYER_BODY,
            proxy_src=_proxy_url(m3u8),
            video_url=video_url,
        )
        return render("FapWatch — Player", body)
    except Exception as e:
        logger.error(f"Play error: {e}")
        return render("Error", render_template_string(
            ERROR_BODY, message="Error resolving video")), 500


@app.route("/play")
def play_redirect():
    url = request.args.get("url") or ""
    return redirect("/video?url=" + quote(url, safe=""))


@app.route("/proxy")
def proxy():
    url = request.args.get("url") or ""
    if not url or not _safe_url(url):
        return "Bad URL", 400
    session = client.ensure_session()
    headers = {
        "User-Agent": UA,
        "Accept": "*/*",
        "Referer": BASE_URL + "/",
        "Origin": BASE_URL,
    }
    rng = request.headers.get("Range")
    if rng:
        headers["Range"] = rng
    try:
        r = session.get(url, headers=headers, timeout=15, stream=True)
        if r.status_code in (401, 403):
            r.close()
            headers["Referer"] = url
            r = session.get(url, headers=headers, timeout=15, stream=True)
    except Exception as e:
        logger.error(f"Proxy fetch failed: {e}")
        return "Upstream fetch failed", 502
    if r.status_code >= 400:
        r.close()
        return f"Upstream error {r.status_code}", r.status_code
    ctype = r.headers.get("Content-Type", "")
    final_url = r.url or url
    is_manifest = (
        urlparse(final_url).path.lower().endswith(".m3u8")
        or "mpegurl" in ctype.lower()
        or ".m3u8" in final_url.lower()
    )
    if is_manifest:
        rewritten = _rewrite_m3u8(r.text, final_url)
        return Response(
            rewritten,
            content_type="application/vnd.apple.mpegurl",
            headers={"Cache-Control": "no-store"},
        )
    resp_headers = {"Cache-Control": "no-store"}
    for h in ("Content-Range", "Accept-Ranges"):
        if h in r.headers:
            resp_headers[h] = r.headers[h]
    return Response(
        stream_with_context(r.iter_content(chunk_size=65536)),
        status=r.status_code,
        content_type=ctype or "application/octet-stream",
        headers=resp_headers,
    )


@app.route("/img")
def image_proxy():
    url = request.args.get("url") or ""
    if not url or not _safe_url(url):
        return "", 400
    session = client.ensure_session()
    try:
        r = session.get(url, timeout=10, headers={
            "User-Agent": UA,
            "Referer": BASE_URL + "/",
            "Accept": "image/*,*/*;q=0.8",
        })
        if r.status_code == 200 and r.headers.get("Content-Type", "").startswith("image"):
            return Response(r.content, content_type=r.headers["Content-Type"],
                            headers={"Cache-Control": "public, max-age=86400"})
    except Exception:
        pass
    return "", 404


@app.route("/api/m3u8")
def api_m3u8():
    video_url = request.args.get("url")
    if not video_url:
        return jsonify({"error": "Missing 'url' parameter"}), 400
    video_url = video_url.split("#")[0]
    try:
        m3u8 = client.get_m3u8_url(video_url)
        if m3u8:
            return jsonify({"success": True, "m3u8_url": m3u8, "video_url": video_url})
        return jsonify({"success": False, "error": "No M3U8 URL found"}), 404
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


@app.route("/api/status")
def status():
    return jsonify({
        "status": "online",
        "logged_in": client.logged_in,
        "session_created": client.session_created,
        "cache_info": client.get_m3u8_url.cache_info()._asdict(),
    })


@app.route("/api/debug")
def debug():
    session = client.ensure_session()
    results = []
    for path in [
        "/api/videos?page=1", "/api/videos/new?page=1",
        "/api/videos?sort=new&page=1", "/videos?page=1",
    ]:
        try:
            r = session.get(BASE_URL + path, timeout=8)
            cnt = 0
            if r.status_code == 200:
                try:
                    items = []
                    _collect_items(r.json(), items)
                    cnt = len(_dedupe(items))
                except Exception:
                    cnt = len(_dedupe(_items_from_html(r.text)))
            results.append({"path": path, "status": r.status_code, "cards": cnt})
        except Exception as e:
            results.append({"path": path, "status": 0, "error": str(e)})
    return jsonify({"logged_in": client.logged_in, "probes": results})


@app.route("/health")
def health():
    return jsonify({"ok": True, "logged_in": client.logged_in})


application = app
