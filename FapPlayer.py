from flask import Flask, request, render_template_string, Response, stream_with_context, redirect
import requests
import re
import os
import json
import time
import logging
import zlib
import gzip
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

_M3U8_CACHE = {}
_M3U8_TTL = 300


class FaphouseClient:
    def __init__(self):
        self.session = None
        self.logged_in = False
        self.session_created = False
        self._last_login_attempt = 0
        self._login_retry_interval = 300

    def ensure_session(self):
        if not self.session:
            self.session = requests.Session()
            self.session.headers.update({
                "User-Agent": UA,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.5",
                "Accept-Encoding": "gzip, deflate, br",
                "DNT": "1",
                "Connection": "keep-alive",
                "Upgrade-Insecure-Requests": "1",
            })
        if not self.logged_in:
            now = time.time()
            if now - self._last_login_attempt > self._login_retry_interval:
                self._last_login_attempt = now
                self.login()
        return self.session

    def login(self):
        if not EMAIL or not PASSWORD:
            logger.error("EMAIL or PASSWORD env missing")
            return False
        try:
            self.session.get(BASE_URL, timeout=8)
            before_cookies = set(self.session.cookies.keys())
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
                    "Accept-Encoding": "gzip, deflate, br",
                },
                timeout=10,
            )
            if r.status_code == 200:
                try:
                    data = r.json()
                except Exception:
                    data = {}
                if data.get("success") is True or data.get("data") or data.get("user") or self._find_token(data):
                    self.logged_in = True
                    self.session_created = True
                    logger.info("Login successful")
                    return True
                new_cookies = set(self.session.cookies.keys()) - before_cookies
                if new_cookies:
                    self.logged_in = True
                    self.session_created = True
                    logger.info(f"Login successful (new cookies: {new_cookies})")
                    return True
                logger.error(f"Login failed, body: {str(data)[:200]}")
                return False
            logger.error(f"Login HTTP {r.status_code}")
            return False
        except Exception as e:
            logger.error(f"Login error: {e}")
            return False

    def _find_token(self, obj):
        if isinstance(obj, dict):
            for k in ("token", "access_token", "accessToken", "jwt", "auth_token", "session_token"):
                v = obj.get(k)
                if isinstance(v, str) and len(v) > 10:
                    return v
            for v in obj.values():
                t = self._find_token(v)
                if t:
                    return t
        elif isinstance(obj, list):
            for v in obj:
                t = self._find_token(v)
                if t:
                    return t
        return None

    def _decode_response(self, response):
        try:
            enc = (response.headers.get("Content-Encoding") or "").lower()
            if enc:
                logger.info(f"Decoding {enc} response")
                if "gzip" in enc:
                    try:
                        return gzip.decompress(response.content).decode("utf-8", errors="ignore")
                    except Exception:
                        pass
                if "deflate" in enc:
                    try:
                        return zlib.decompress(response.content).decode("utf-8", errors="ignore")
                    except Exception:
                        try:
                            return zlib.decompress(response.content, -zlib.MAX_WBITS).decode("utf-8", errors="ignore")
                        except Exception:
                            pass
                if "br" in enc:
                    try:
                        import brotli
                        return brotli.decompress(response.content).decode("utf-8", errors="ignore")
                    except ImportError:
                        logger.warning("brotli not installed")
                    except Exception:
                        pass
            try:
                return response.text
            except Exception:
                return response.text if response.text else str(response.content)
        except Exception as e:
            logger.error(f"Decode error: {e}")
            return response.text or ""

    def _normalize_url(self, u):
        if not u or not isinstance(u, str):
            return None
        u = u.strip()
        if u.startswith("//"):
            return "https:" + u
        if u.startswith("/"):
            return urljoin(BASE_URL, u)
        if u.startswith("http"):
            return u
        return None

    def _find_m3u8_in_json(self, obj):
        if isinstance(obj, str):
            if ".m3u8" in obj:
                u = obj.replace("\\/", "/").replace("\\u0026", "&").replace("&amp;", "&")
                return self._normalize_url(u)
            return None
        if isinstance(obj, dict):
            for key in (
                "hls", "hlsUrl", "hls_url", "stream", "streamUrl", "stream_url",
                "source", "src", "file", "url", "playlist", "master",
                "video_url", "videoUrl",
            ):
                if key in obj:
                    u = self._find_m3u8_in_json(obj[key])
                    if u:
                        return u
            for v in obj.values():
                u = self._find_m3u8_in_json(v)
                if u:
                    return u
        if isinstance(obj, list):
            for v in obj:
                u = self._find_m3u8_in_json(v)
                if u:
                    return u
        return None

    def _extract_m3u8_from_html(self, html):
        if not html:
            return None
        html_clean = html.replace("\\/", "/").replace("\\u0026", "&").replace("&amp;", "&")
        html_clean = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", html_clean)

        patterns = [
            r'https?://[^\s"\'<>]+?\.m3u8[^\s"\'<>]*',
            r'//[^\s"\'<>]+?\.m3u8[^\s"\'<>]*',
            r'["\']([^"\']+?\.m3u8[^"\']*)["\']',
            r'src\s*=\s*["\']([^"\']+?\.m3u8[^"\']*)["\']',
            r'href\s*=\s*["\']([^"\']+?\.m3u8[^"\']*)["\']',
            r'file\s*[:=]\s*["\']?([^"\'\s]+?\.m3u8[^"\'\s]*)',
            r'url\s*[:=]\s*["\']?([^"\'\s]+?\.m3u8[^"\'\s]*)',
            r'source\s*[:=]\s*["\']?([^"\'\s]+?\.m3u8[^"\'\s]*)',
        ]
        for pat in patterns:
            for m in re.findall(pat, html_clean, re.I | re.S):
                u = m if isinstance(m, str) else m[0]
                u = u.strip().split('"')[0].split("'")[0]
                u = self._normalize_url(u)
                if u and ".m3u8" in u:
                    return u

        for pattern in (
            r'<script[^>]*type="application/ld\+json"[^>]*>(.*?)</script>',
            r'<script[^>]*id="__NEXT_DATA__"[^>]*>(.*?)</script>',
        ):
            for m in re.finditer(pattern, html_clean, re.S | re.I):
                try:
                    data = json.loads(m.group(1))
                    u = self._find_m3u8_in_json(data)
                    if u:
                        return u
                except Exception:
                    pass
        return None

    def _extract_slug(self, video_url):
        path = urlparse(video_url).path
        m = re.search(r"/videos/([^/?#]+)", path)
        return m.group(1) if m else None

    def get_m3u8_url(self, video_url):
        video_url = video_url.split("#")[0]
        now = time.time()
        if video_url in _M3U8_CACHE:
            ts, u = _M3U8_CACHE[video_url]
            if now - ts < _M3U8_TTL:
                return u

        session = self.ensure_session()
        headers = {
            "User-Agent": UA,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.5",
            "Accept-Encoding": "gzip, deflate, br",
            "Referer": BASE_URL + "/",
            "DNT": "1",
            "Connection": "keep-alive",
            "Upgrade-Insecure-Requests": "1",
        }
        m3u8 = None

        try:
            r = session.get(video_url, headers=headers, timeout=12)
            logger.info(f"Video page status: {r.status_code}, enc: {r.headers.get('Content-Encoding')}")
            if r.status_code == 200:
                html = self._decode_response(r)
                logger.info(f"HTML len={len(html)}, has_m3u8={'.m3u8' in html}")
                m3u8 = self._extract_m3u8_from_html(html)
        except Exception as e:
            logger.warning(f"Video page fetch failed: {e}")

        if not m3u8:
            try:
                r2 = session.get(video_url, headers={**headers, "Accept": "application/json"}, timeout=8)
                if r2.status_code == 200:
                    try:
                        data = r2.json()
                        m3u8 = self._find_m3u8_in_json(data)
                    except Exception:
                        pass
            except Exception:
                pass

        if not m3u8:
            slug = self._extract_slug(video_url)
            if slug:
                for ep in (
                    f"/api/videos/{slug}",
                    f"/api/video/{slug}",
                    f"/api/videos/{slug}/stream",
                    f"/api/videos/{slug}/sources",
                ):
                    try:
                        pr = session.get(
                            BASE_URL + ep,
                            headers={
                                "Accept": "application/json",
                                "Referer": BASE_URL + "/",
                                "User-Agent": UA,
                                "Accept-Encoding": "gzip, deflate, br",
                            },
                            timeout=5,
                        )
                        if pr.status_code == 200:
                            try:
                                data = pr.json()
                                m3u8 = self._find_m3u8_in_json(data)
                                if m3u8:
                                    break
                            except Exception:
                                pass
                    except Exception:
                        continue

        if m3u8:
            _M3U8_CACHE[video_url] = (now, m3u8)
            logger.info(f"Found m3u8 for {video_url}")
        else:
            logger.warning(f"No m3u8 found for {video_url} (logged_in={self.logged_in})")
        return m3u8


client = FaphouseClient()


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
<div class="empty">No videos loaded.</div>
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
        "Accept-Encoding": "gzip, deflate, br",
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


application = app

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "5000")), debug=False)
