from flask import Flask, jsonify, request, render_template_string, Response, stream_with_context
import requests
import re
import os
import logging
from functools import lru_cache
from urllib.parse import urljoin, urlparse, quote

app = Flask(__name__)
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

BASE_URL = "https://faphouse2.com"
EMAIL = os.environ.get("EMAIL", "ENTER_YOUR_EMAIL")
PASSWORD = os.environ.get("PASSWORD", "ENTER_YOUR_PASSWORD")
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
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.5",
                "DNT": "1",
                "Connection": "keep-alive",
                "Upgrade-Insecure-Requests": "1",
            })
            self.login()
        return self.session

    def login(self):
        logger.info("Logging in...")
        try:
            self.session.get(BASE_URL, timeout=10)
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
                timeout=15,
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
            r = session.get(video_url, headers=headers, timeout=15)
            if r.status_code == 200:
                m3u8 = self._extract_m3u8(r.text)
                if m3u8:
                    return m3u8
        except Exception as e:
            logger.warning(f"Session fetch failed: {e}")

        try:
            r = requests.get(video_url, headers=headers, timeout=15)
            if r.status_code == 200:
                m3u8 = self._extract_m3u8(r.text)
                if m3u8:
                    return m3u8
        except Exception as e:
            logger.warning(f"Guest fetch failed: {e}")
        return None


client = FaphouseClient()


# ---------- proxy helpers ----------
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


# ---------- pages ----------
INDEX_HTML = """<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Faphouse Player</title>
<style>body{background:#0b0b0f;color:#ececf1;font-family:system-ui;margin:0;padding:40px}
.box{max-width:720px;margin:0 auto}input{width:100%;padding:12px;border-radius:8px;border:1px solid #333;background:#15151c;color:#fff}
button{margin-top:10px;padding:12px 20px;border:0;border-radius:8px;background:#e6a70c;color:#111;font-weight:700;cursor:pointer}
a{color:#e6a70c}</style></head><body><div class="box">
<h2>Faphouse Player</h2>
<form action="/play" method="get">
<input name="url" placeholder="https://faphouse2.com/videos/..." required>
<button type="submit">Watch Now</button>
</form>
<p><a href="/api/status">/api/status</a></p>
</div></body></html>"""

PLAYER_HTML = """<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Faphouse Player</title>
<style>body{background:#0b0b0f;color:#ececf1;font-family:system-ui;margin:0}
.wrap{max-width:1100px;margin:0 auto;padding:20px}video{width:100%;background:#000;border-radius:10px}
a{color:#e6a70c}.meta{color:#9a9aa8;font-size:13px;margin-top:8px;word-break:break-all}</style>
</head><body><div class="wrap">
<p><a href="/">← Home</a></p>
<h3>Faphouse ULTRA</h3>
<video id="v" controls playsinline autoplay></video>
<p class="meta">{{ video_url }}</p>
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
  hls.on(Hls.Events.ERROR, (_, data) => { console.error(data); });
} else {
  video.src = src;
  video.play().catch(() => {});
}
</script>
</body></html>"""

ERROR_HTML = """<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Faphouse Player</title>
<style>body{background:#0b0b0f;color:#ececf1;font-family:system-ui;margin:0;padding:40px}
.box{max-width:640px;margin:0 auto}a{color:#e6a70c}</style></head><body><div class="box">
<h2>Could not play</h2><p>{{ error }}</p><p><a href="/">← Home</a></p>
</div></body></html>"""


# ---------- routes ----------
@app.route("/")
def index():
    return render_template_string(INDEX_HTML)


@app.route("/play")
def play_video():
    video_url = (request.args.get("url") or "").strip()
    if not video_url:
        return "No URL provided", 400
    if "#" in video_url:
        video_url = video_url.split("#")[0]
    try:
        m3u8 = client.get_m3u8_url(video_url)
        if not m3u8:
            return render_template_string(
                ERROR_HTML,
                error="Could not find an M3U8 stream for this page."
            ), 404
        proxy_src = _proxy_url(m3u8)
        return render_template_string(
            PLAYER_HTML,
            proxy_src=proxy_src,
            video_url=video_url
        )
    except Exception as e:
        logger.error(f"Play error: {e}")
        return render_template_string(
            ERROR_HTML,
            error="Error while resolving video."
        ), 500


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
        r = session.get(url, headers=headers, timeout=20, stream=True)
        if r.status_code in (401, 403):
            r.close()
            headers["Referer"] = url
            r = session.get(url, headers=headers, timeout=20, stream=True)
    except Exception as e:
        logger.error(f"Proxy fetch failed: {e}")
        return "Upstream fetch failed", 502

    if r.status_code >= 400:
        r.close()
        return f"Upstream error {r.status_code}", r.status_code

    ctype = r.headers.get("Content-Type", "")
    is_manifest = (
        urlparse(url).path.lower().endswith(".m3u8")
        or "mpegurl" in ctype.lower()
        or ".m3u8" in url.lower()
    )

    if is_manifest:
        rewritten = _rewrite_m3u8(r.text, url)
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


@app.route("/api/m3u8")
def get_m3u8():
    video_url = request.args.get("url")
    if not video_url:
        return jsonify({"error": "Missing 'url' parameter"}), 400
    try:
        if "#" in video_url:
            video_url = video_url.split("#")[0]
        m3u8 = client.get_m3u8_url(video_url)
        if m3u8:
            return jsonify({
                "success": True,
                "m3u8_url": m3u8,
                "video_url": video_url,
            })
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


@app.route("/health")
def health():
    return jsonify({"ok": True, "logged_in": client.logged_in})


application = app
