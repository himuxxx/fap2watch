from flask import Flask, request, render_template_string, Response, stream_with_context, redirect
import requests
import re
import os
import json
import time
import random
import logging
import zlib
import gzip
import threading
from urllib.parse import urljoin, urlparse, quote

app = Flask(__name__)
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

BASE_URL = "https://faphouse2.com"
EMAIL = os.environ.get("EMAIL", "")
PASSWORD = os.environ.get("PASSWORD", "")
ADMIN_KEY = os.environ.get("ADMIN_KEY", "")
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

ULTRA_API = "https://ultra-api-008f.onrender.com/api/faphouse"

# ---------------- shared session store (Upstash Redis REST) ----------------
REDIS_URL = os.environ.get("UPSTASH_REDIS_REST_URL", "").rstrip("/")
REDIS_TOKEN = os.environ.get("UPSTASH_REDIS_REST_TOKEN", "")
COOKIE_KEY = "faphouse:cookie_record:v1"
LOCK_KEY = "faphouse:login_lock:v1"
LOCK_TTL = 45
LOCAL_COOKIE_FILE = "/tmp/fh_cookie_record.json"
_LOCAL_LOCK = threading.Lock()


def _redis_cmd(cmd):
    if not REDIS_URL or not REDIS_TOKEN:
        return None
    try:
        r = requests.post(
            REDIS_URL,
            json=cmd,
            headers={
                "Authorization": f"Bearer {REDIS_TOKEN}",
                "Content-Type": "application/json",
            },
            timeout=5,
        )
        if r.status_code == 200:
            return r.json()
        logger.warning(f"Redis HTTP {r.status_code}: {r.text[:120]}")
    except Exception as e:
        logger.warning(f"Redis error: {e}")
    return None


def _cookie_get():
    if REDIS_URL and REDIS_TOKEN:
        res = _redis_cmd(["GET", COOKIE_KEY])
        if res and res.get("result"):
            return res["result"]
        return None
    try:
        with open(LOCAL_COOKIE_FILE) as f:
            return f.read()
    except Exception:
        return None


def _cookie_set(val):
    if REDIS_URL and REDIS_TOKEN:
        _redis_cmd(["SET", COOKIE_KEY, val])
        return
    try:
        with open(LOCAL_COOKIE_FILE, "w") as f:
            f.write(val)
    except Exception:
        pass


def _cookie_del():
    if REDIS_URL and REDIS_TOKEN:
        _redis_cmd(["DEL", COOKIE_KEY])
        return
    try:
        os.remove(LOCAL_COOKIE_FILE)
    except Exception:
        pass


def _acquire_lock():
    if REDIS_URL and REDIS_TOKEN:
        res = _redis_cmd(["SET", LOCK_KEY, str(time.time()), "NX", "EX", LOCK_TTL])
        return bool(res and res.get("result") == "OK")
    return _LOCAL_LOCK.acquire(blocking=False)


def _release_lock():
    if REDIS_URL and REDIS_TOKEN:
        _redis_cmd(["DEL", LOCK_KEY])
        return
    try:
        _LOCAL_LOCK.release()
    except Exception:
        pass


_STREAM_CACHE = {}
_STREAM_TTL = 300


class FaphouseClient:
    def __init__(self):
        self.session = None
        self.logged_in = False
        self._cookie_ts = 0.0

    # ---------------- cookie record ----------------
    def _save_cookies(self):
        try:
            jar = []
            for c in self.session.cookies:
                jar.append({
                    "name": c.name,
                    "value": c.value,
                    "domain": c.domain,
                    "path": c.path,
                })
            ts = time.time()
            rec = json.dumps({"ts": ts, "cookies": jar})
            _cookie_set(rec)
            self._cookie_ts = ts
            logger.info(f"Cookies saved to shared store ({len(jar)})")
        except Exception as e:
            logger.warning(f"Cookie save failed: {e}")

    def _load_cookies(self, force=False, max_age=None):
        rec = _cookie_get()
        if not rec:
            return False
        try:
            data = json.loads(rec)
        except Exception:
            return False
        jar = data.get("cookies") or []
        ts = float(data.get("ts") or 0)
        if not jar:
            return False
        if max_age and (time.time() - ts) > max_age:
            logger.info("Stored cookies too old, ignoring")
            return False
        if not force and ts <= self._cookie_ts:
            return False
        for c in jar:
            name = c.get("name")
            val = c.get("value")
            if not name or val is None:
                continue
            try:
                self.session.cookies.set(
                    name, val,
                    domain=c.get("domain") or ".faphouse2.com",
                    path=c.get("path") or "/",
                )
            except Exception:
                pass
        self._cookie_ts = ts
        self.logged_in = True
        logger.info(f"Loaded shared cookies (ts={int(ts)})")
        return True

    def _refresh_if_newer(self):
        rec = _cookie_get()
        if not rec:
            return False
        try:
            data = json.loads(rec)
            ts = float(data.get("ts") or 0)
        except Exception:
            return False
        if ts > self._cookie_ts:
            try:
                self.session.cookies.clear()
            except Exception:
                pass
            return self._load_cookies(force=True)
        return False

    # ---------------- session / login ----------------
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
            if not self._load_cookies(max_age=7 * 24 * 3600):
                self._login_shared()
        return self.session

    def _login_shared(self):
        if _acquire_lock():
            try:
                if self._load_cookies(force=True, max_age=7 * 24 * 3600):
                    return True
                ok = self.login()
                if ok:
                    self._save_cookies()
                return ok
            finally:
                _release_lock()
        else:
            logger.info("Another instance is logging in, waiting for cookies...")
            for _ in range(40):
                time.sleep(0.5)
                if self._load_cookies(force=True, max_age=7 * 24 * 3600):
                    return True
            ok = self.login()
            if ok:
                self._save_cookies()
            return ok

    def login(self):
        if not EMAIL or not PASSWORD:
            logger.error("EMAIL or PASSWORD env missing")
            return False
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
                    "Accept-Encoding": "gzip, deflate, br",
                },
                timeout=10,
            )
            if r.status_code != 200:
                logger.error(f"Login HTTP {r.status_code}")
                return False
            try:
                data = r.json()
            except Exception:
                logger.error("Login response not JSON")
                return False

            logger.info(f"Login response keys: {list(data.keys())[:10]}")
            ok = (
                data.get("success") is True
                or bool(data.get("data"))
                or bool(data.get("user"))
                or bool(self._find_token(data))
            )
            if not ok:
                logger.error(f"Login rejected: {str(data)[:300]}")
                return False

            self.logged_in = True
            self._set_age_cookies()
            try:
                self.session.get(BASE_URL, timeout=8)
            except Exception:
                pass
            logger.info("Login verified")
            return True
        except Exception as e:
            logger.error(f"Login error: {e}")
            return False

    def _set_age_cookies(self):
        for cname in (
            "age_verified", "adult", "nsfw",
            "confirmed-adult", "age_confirmed",
            "age_gate", "adult_confirmed",
        ):
            try:
                self.session.cookies.set(cname, "1", domain=".faphouse2.com", path="/")
            except Exception:
                pass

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

    # ---------------- decode ----------------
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

    # ---------------- stream extraction ----------------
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

    def _looks_stream(self, u):
        if not u or not isinstance(u, str):
            return False
        ul = u.lower()
        if not (ul.startswith("http") or ul.startswith("//") or ul.startswith("/")):
            return False
        return any(x in ul for x in (
            ".m3u8", ".mpd", ".mp4", "manifest", "playlist",
            "stream", "videourl", "video_url",
        ))

    def _is_trailer(self, u):
        return bool(u) and "trailer" in u.lower()

    def _find_m3u8_in_json(self, obj):
        if isinstance(obj, str):
            s = obj.replace("\\/", "/").replace("\\u0026", "&").replace("&amp;", "&")
            if self._looks_stream(s):
                return self._normalize_url(s)
            return None
        if isinstance(obj, dict):
            for key in (
                "hls", "hlsUrl", "hls_url", "stream", "streamUrl", "stream_url",
                "source", "src", "file", "url", "playlist", "master",
                "video_url", "videoUrl", "mp4", "dash", "manifest",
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

    def _extract_stream_from_html(self, html):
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
                    if u and not self._is_trailer(u):
                        return u
                except Exception:
                    pass

        for pat in (
            r'https?://[^\s"\'<>]+?\.mpd[^\s"\'<>]*',
            r'//[^\s"\'<>]+?\.mpd[^\s"\'<>]*',
            r'https?://[^\s"\'<>]+?\.mp4[^\s"\'<>]*',
            r'//[^\s"\'<>]+?\.mp4[^\s"\'<>]*',
        ):
            for m in re.findall(pat, html_clean, re.I | re.S):
                u = m if isinstance(m, str) else m[0]
                u = u.strip().split('"')[0].split("'")[0]
                u = self._normalize_url(u)
                if u and not self._is_trailer(u):
                    return u
        return None

    def _fetch_from_ultra_api(self, video_url):
        try:
            r = requests.get(
                ULTRA_API,
                params={"url": video_url},
                headers={"User-Agent": UA, "Accept": "application/json"},
                timeout=25,
            )
            logger.info(f"Ultra API status: {r.status_code}")
            if r.status_code != 200:
                return None
            data = r.json()
            if not data.get("status"):
                logger.warning(f"Ultra API error: {str(data)[:200]}")
                return None
            d = data.get("data") or {}
            m3u8 = d.get("m3u8_link")
            if m3u8 and not self._is_trailer(m3u8):
                logger.info("Ultra API returned m3u8_link")
                return m3u8
            for q in (d.get("available_qualities") or []):
                u = q.get("url")
                if u and not self._is_trailer(u):
                    logger.info("Ultra API returned quality URL")
                    return u
        except Exception as e:
            logger.warning(f"Ultra API fetch failed: {e}")
        return None

    def _extract_slug(self, video_url):
        path = urlparse(video_url).path
        m = re.search(r"/videos/([^/?#]+)", path)
        return m.group(1) if m else None

    def get_stream_url(self, video_url):
        video_url = video_url.split("#")[0]
        now = time.time()
        if video_url in _STREAM_CACHE:
            ts, u = _STREAM_CACHE[video_url]
            if now - ts < _STREAM_TTL:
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
        stream = None

        try:
            r = session.get(video_url, headers=headers, timeout=12)
            logger.info(f"Video page status: {r.status_code}, enc: {r.headers.get('Content-Encoding')}")
            if r.status_code == 200:
                html = self._decode_response(r)
                logger.info(
                    f"HTML len={len(html)}, "
                    f"m3u8={'.m3u8' in html}, "
                    f"mp4={'.mp4' in html}, "
                    f"mpd={'.mpd' in html}, "
                    f"trailer={'trailer' in html.lower()}"
                )
                stream = self._extract_stream_from_html(html)
        except Exception as e:
            logger.warning(f"Video page fetch failed: {e}")

        # অন্য ইনস্ট্যান্স নতুন কুকি সেভ করে থাকলে সেটা নিয়ে আবার চেষ্টা
        if not stream and self._refresh_if_newer():
            logger.info("Newer shared cookies found — retrying video page")
            try:
                r = session.get(video_url, headers=headers, timeout=12)
                if r.status_code == 200:
                    html = self._decode_response(r)
                    logger.info(
                        f"Retry HTML len={len(html)}, "
                        f"m3u8={'.m3u8' in html}, "
                        f"mp4={'.mp4' in html}, "
                        f"trailer={'trailer' in html.lower()}"
                    )
                    stream = self._extract_stream_from_html(html)
            except Exception as e:
                logger.warning(f"Retry fetch failed: {e}")

        if not stream:
            stream = self._fetch_from_ultra_api(video_url)

        if not stream:
            slug = self._extract_slug(video_url)
            if slug:
                vid = slug.split("-")[-1]
                for ep in (
                    f"/api/videos/{slug}",
                    f"/api/video/{slug}",
                    f"/api/videos/{vid}",
                    f"/api/video/{vid}",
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
                                s = self._find_m3u8_in_json(data)
                                if s and not self._is_trailer(s):
                                    stream = s
                                    break
                            except Exception:
                                pass
                    except Exception:
                        continue

        if stream:
            _STREAM_CACHE[video_url] = (now, stream)
            logger.info(f"Found stream for {video_url}")
        else:
            logger.warning(f"No stream found for {video_url} (logged_in={self.logged_in})")
        return stream


client = FaphouseClient()


# ---------------- proxy helpers ----------------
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


def _is_locked_title(title):
    return bool(title) and "locked due to age restriction" in str(title).lower()


# ---------------- listing scrape ----------------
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
        if title and not _is_locked_title(title) and (url or slug or vid):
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
        if _is_locked_title(title):
            continue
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


# ---------------- templates (একই আগের মতো) ----------------
BASE_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#08080c">
<title>{{ title }}</title>
<style>
:root{
  --bg:#08080c; --bg-elev:#12121a; --card:#15151e; --border:#23232f;
  --fg:#f2f2f7; --muted:#8e8e9e;
  --accent:#f5b50a; --accent-2:#ff8a00;
  --radius:14px;
}
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
html,body{margin:0;padding:0}
body{
  background:
    radial-gradient(900px 480px at 10% -10%, rgba(245,181,10,.10), transparent 60%),
    radial-gradient(700px 420px at 100% 0%, rgba(255,138,0,.07), transparent 55%),
    var(--bg);
  color:var(--fg);
  font:15px/1.45 system-ui,-apple-system,"Segoe UI",Roboto,Arial,sans-serif;
  min-height:100vh;
  overscroll-behavior-y:none;
  padding-bottom:calc(66px + env(safe-area-inset-bottom));
}
a{color:inherit}
img{display:block;max-width:100%}
.top{position:sticky;top:0;z-index:30;background:rgba(8,8,12,.82);
  backdrop-filter:blur(14px) saturate(140%);-webkit-backdrop-filter:blur(14px) saturate(140%);
  border-bottom:1px solid var(--border);}
.top-inner{max-width:1440px;margin:0 auto;padding:10px 14px;display:flex;align-items:center;gap:10px;}
.logo{display:flex;align-items:center;gap:8px;font-weight:800;font-size:20px;letter-spacing:.4px;
  text-decoration:none;flex-shrink:0;background:linear-gradient(90deg,var(--accent),var(--accent-2));
  -webkit-background-clip:text;background-clip:text;color:transparent;}
.logo .dot{width:10px;height:10px;border-radius:50%;background:var(--accent);
  box-shadow:0 0 12px var(--accent);flex-shrink:0;}
form.search{flex:1;display:flex;align-items:center;gap:0;min-width:0;background:var(--bg-elev);
  border:1px solid var(--border);border-radius:999px;padding:3px;transition:border-color .15s,box-shadow .15s;}
form.search:focus-within{border-color:rgba(245,181,10,.55);box-shadow:0 0 0 3px rgba(245,181,10,.12);}
form.search input{flex:1;min-width:0;background:transparent;border:0;outline:none;color:var(--fg);
  font-size:14px;padding:9px 14px;}
form.search input::placeholder{color:#6d6d7e}
form.search button{flex-shrink:0;display:grid;place-items:center;width:38px;height:38px;border:0;
  border-radius:999px;cursor:pointer;background:linear-gradient(135deg,var(--accent),var(--accent-2));
  color:#111;transition:filter .15s,transform .1s;}
form.search button:active{transform:scale(.95)}
form.search button:hover{filter:brightness(1.08)}
.wrap{max-width:1440px;margin:0 auto;padding:16px 14px 24px}
.section-head{display:flex;align-items:baseline;justify-content:space-between;gap:12px;margin:4px 0 14px;}
.section-head h1{font-size:19px;font-weight:800;margin:0;letter-spacing:.2px}
.section-head .count{color:var(--muted);font-size:12.5px}
.grid{display:grid;gap:12px;grid-template-columns:repeat(2,minmax(0,1fr));}
@media (min-width:560px){.grid{grid-template-columns:repeat(3,minmax(0,1fr));gap:14px}}
@media (min-width:860px){.grid{grid-template-columns:repeat(4,minmax(0,1fr));gap:16px}}
@media (min-width:1200px){.grid{grid-template-columns:repeat(5,minmax(0,1fr))}}
.card{position:relative;display:block;background:var(--card);border:1px solid var(--border);
  border-radius:var(--radius);overflow:hidden;text-decoration:none;
  transition:transform .16s ease,box-shadow .16s ease,border-color .16s ease;will-change:transform;}
.card:hover{transform:translateY(-3px);border-color:rgba(245,181,10,.35);box-shadow:0 10px 26px rgba(0,0,0,.55);}
.card:active{transform:scale(.98)}
.thumb-wrap{position:relative;aspect-ratio:16/10;background:#1a1a24;overflow:hidden;}
.thumb{width:100%;height:100%;object-fit:cover;transition:transform .35s ease,filter .2s ease;}
.card:hover .thumb{transform:scale(1.05);filter:brightness(1.08)}
.thumb-wrap::after{content:"";position:absolute;inset:0;
  background:linear-gradient(to top,rgba(0,0,0,.55) 0%,rgba(0,0,0,0) 45%);pointer-events:none;}
.play-badge{position:absolute;right:8px;bottom:8px;z-index:2;width:30px;height:30px;border-radius:50%;
  display:grid;place-items:center;background:rgba(8,8,12,.72);border:1px solid rgba(255,255,255,.18);
  backdrop-filter:blur(4px);color:var(--accent);transition:background .15s,transform .15s;}
.card:hover .play-badge{background:var(--accent);color:#111;transform:scale(1.08)}
.card .t{padding:9px 10px 10px;font-size:12.5px;font-weight:600;line-height:1.32;
  display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;min-height:2.64em;}
@media (min-width:860px){.card .t{font-size:13.5px;padding:10px 12px 12px}}
.ph{width:100%;height:100%;display:grid;place-items:center;color:#55556a;font-size:11.5px;letter-spacing:.3px;
  background:repeating-linear-gradient(45deg,#181822,#181822 8px,#1d1d29 8px,#1d1d29 16px);}
.pager{display:flex;gap:10px;justify-content:center;flex-wrap:wrap;margin:26px 0 8px}
.pager a{display:inline-flex;align-items:center;gap:6px;min-height:44px;padding:0 20px;
  border:1px solid var(--border);border-radius:999px;background:var(--bg-elev);color:var(--fg);
  text-decoration:none;font-size:14px;font-weight:600;transition:border-color .15s,background .15s,transform .1s;}
.pager a:hover{border-color:var(--accent);background:#1a1a25}
.pager a:active{transform:scale(.96)}
.pager a.primary{background:linear-gradient(135deg,var(--accent),var(--accent-2));color:#111;border-color:transparent;}
.empty{display:flex;flex-direction:column;align-items:center;justify-content:center;text-align:center;
  padding:64px 16px;color:var(--muted);gap:10px;}
.empty .icon{width:64px;height:64px;border-radius:50%;display:grid;place-items:center;
  background:var(--bg-elev);border:1px solid var(--border);color:var(--accent);margin-bottom:6px;}
.empty h2{color:var(--fg);font-size:18px;margin:0;font-weight:700}
.empty p{margin:0;font-size:13.5px;max-width:340px}
.empty .btn{margin-top:10px;display:inline-flex;align-items:center;gap:6px;padding:11px 22px;
  border-radius:999px;background:linear-gradient(135deg,var(--accent),var(--accent-2));color:#111;
  font-weight:700;font-size:14px;text-decoration:none;}
.player{max-width:1100px;margin:0 auto}
.back{display:inline-flex;align-items:center;gap:6px;color:var(--accent);text-decoration:none;
  font-size:14px;font-weight:600;padding:8px 0;margin-bottom:8px;}
.back:hover{text-decoration:underline}
.video-shell{position:relative;width:100%;aspect-ratio:16/9;background:#000;border-radius:16px;
  overflow:hidden;border:1px solid var(--border);box-shadow:0 18px 48px rgba(0,0,0,.6);}
.video-shell video{width:100%;height:100%;display:block;background:#000}
.video-info{margin-top:14px;background:var(--card);border:1px solid var(--border);border-radius:var(--radius);
  padding:14px 16px;display:flex;flex-direction:column;gap:8px;}
.video-info .title{font-size:15px;font-weight:700;line-height:1.35;word-break:break-word}
.video-info .meta{color:var(--muted);font-size:12px;word-break:break-all}
.video-info .row{display:flex;gap:8px;flex-wrap:wrap;margin-top:2px}
.chip{display:inline-flex;align-items:center;gap:5px;padding:6px 12px;border-radius:999px;
  background:var(--bg-elev);border:1px solid var(--border);color:var(--muted);font-size:12px;text-decoration:none;}
.chip:hover{border-color:var(--accent);color:var(--fg)}
.bottom-nav{display:none;position:fixed;left:0;right:0;bottom:0;z-index:40;background:rgba(10,10,15,.9);
  backdrop-filter:blur(14px);-webkit-backdrop-filter:blur(14px);border-top:1px solid var(--border);
  padding:6px 8px calc(6px + env(safe-area-inset-bottom));}
.bottom-nav .inner{display:flex;justify-content:space-around;align-items:center}
.bottom-nav a{display:flex;flex-direction:column;align-items:center;gap:3px;padding:6px 14px;border-radius:12px;
  color:var(--muted);text-decoration:none;font-size:10.5px;font-weight:600;letter-spacing:.2px;min-width:64px;}
.bottom-nav a svg{width:20px;height:20px}
.bottom-nav a.active{color:var(--accent)}
.bottom-nav a:active{background:rgba(245,181,10,.08)}
@media (max-width:767px){.bottom-nav{display:block}.wrap{padding-bottom:20px}}
@media (min-width:768px){body{padding-bottom:0}}
</style>
</head>
<body>
<header class="top">
  <div class="top-inner">
    <a class="logo" href="/"><span class="dot"></span>FapWatch</a>
    <form class="search" action="/search" method="get" role="search">
      <input name="q" type="search" inputmode="search" autocomplete="off"
             placeholder="Search videos…" value="{{ q or '' }}" aria-label="Search videos">
      <button type="submit" aria-label="Search">
        <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round"><circle cx="11" cy="11" r="7"/><path d="M20 20l-3.5-3.5"/></svg>
      </button>
    </form>
  </div>
</header>
<main class="wrap">{{ body|safe }}</main>
<nav class="bottom-nav" aria-label="Bottom navigation">
  <div class="inner">
    <a href="/" class="{% if request.path == '/' or request.path == '/search' %}active{% endif %}">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 10.5L12 3l9 7.5"/><path d="M5 9.5V21h5v-6h4v6h5V9.5"/></svg>
      Home
    </a>
    <a href="/random">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="3" width="18" height="18" rx="4"/><circle cx="8.5" cy="8.5" r="1.3" fill="currentColor" stroke="none"/><circle cx="15.5" cy="15.5" r="1.3" fill="currentColor" stroke="none"/><circle cx="15.5" cy="8.5" r="1.3" fill="currentColor" stroke="none"/><circle cx="8.5" cy="15.5" r="1.3" fill="currentColor" stroke="none"/></svg>
      Random
    </a>
    <a href="#top" onclick="window.scrollTo({top:0,behavior:'smooth'});return false;">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 19V5"/><path d="M5 12l7-7 7 7"/></svg>
      Top
    </a>
  </div>
</nav>
</body>
</html>"""

GRID_BODY = """
<div class="section-head">
  <h1>{{ heading }}</h1>
  {% if cards %}<span class="count">{{ cards|length }} videos</span>{% endif %}
</div>
{% if cards %}
<div class="grid">
{% for c in cards %}
  <a class="card" href="/video?url={{ c.url|urlencode }}">
    <div class="thumb-wrap">
      {% if c.thumb %}
        <img class="thumb" loading="lazy" decoding="async" src="{{ c.thumb_proxy }}" alt="">
      {% else %}
        <div class="ph">no preview</div>
      {% endif %}
      <span class="play-badge">
        <svg width="12" height="12" viewBox="0 0 24 24" fill="currentColor"><path d="M8 5v14l11-7z"/></svg>
      </span>
    </div>
    <div class="t">{{ c.title }}</div>
  </a>
{% endfor %}
</div>
<div class="pager">
  {% if page > 1 %}<a href="{{ prev_link }}">← Previous</a>{% endif %}
  {% if cards|length >= 15 %}<a class="primary" href="{{ next_link }}">Next →</a>{% endif %}
</div>
{% else %}
<div class="empty">
  <div class="icon">
    <svg width="28" height="28" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="4" width="18" height="16" rx="3"/><path d="M10 9l5 3-5 3z" fill="currentColor" stroke="none"/></svg>
  </div>
  <h2>No videos loaded</h2>
  <p>Login check koro ba abar try koro — server log e login status dekha jabe.</p>
  <a class="btn" href="/">Refresh</a>
</div>
{% endif %}
"""

PLAYER_BODY = """
<div class="player">
  <a class="back" href="javascript:history.back()">← Back</a>
  <div class="video-shell">
    <video id="v" controls playsinline autoplay preload="metadata"></video>
  </div>
  <div class="video-info">
    <div class="title">{{ title_text }}</div>
    <div class="meta">{{ video_url }}</div>
    <div class="row">
      <a class="chip" href="/">Home</a>
      <a class="chip" href="/random">Random</a>
      <a class="chip" href="{{ video_url }}" target="_blank" rel="noopener">Original page ↗</a>
    </div>
  </div>
</div>
<script src="https://cdn.jsdelivr.net/npm/hls.js@1"></script>
<script>
const src = {{ proxy_src|tojson }};
const video = document.getElementById("v");
if (src.toLowerCase().includes(".m3u8")) {
  if (window.Hls && Hls.isSupported()) {
    const hls = new Hls({ maxBufferLength: 30, enableWorker: true });
    hls.loadSource(src);
    hls.attachMedia(video);
    hls.on(Hls.Events.MANIFEST_PARSED, () => { video.play().catch(() => {}); });
    hls.on(Hls.Events.ERROR, (_, data) => {
      if (data && data.fatal) {
        if (data.type === Hls.ErrorTypes.NETWORK_ERROR) hls.startLoad();
        else if (data.type === Hls.ErrorTypes.MEDIA_ERROR) hls.recoverMediaError();
      }
    });
  } else {
    video.src = src;
    video.play().catch(() => {});
  }
} else {
  video.src = src;
  video.play().catch(() => {});
}
</script>
"""

ERROR_BODY = """
<div class="empty">
  <div class="icon">
    <svg width="28" height="28" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><path d="M12 8v5"/><circle cx="12" cy="16.5" r="1" fill="currentColor" stroke="none"/></svg>
  </div>
  <h2>{{ message }}</h2>
  <p>Stream পাওয়া যায়নি। অন্য ভিডিও ট্রাই করো বা আবার লোড করো।</p>
  <a class="btn" href="/">← Home</a>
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


def _slug_to_title(video_url):
    slug = client._extract_slug(video_url) or ""
    slug = re.sub(r"-[A-Za-z0-9]{5,8}$", "", slug)
    slug = slug.replace("-", " ").strip()
    return slug.title() if slug else "Now playing"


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


@app.route("/random")
def random_video():
    try:
        cards = get_cards("home", page=1)
    except Exception:
        cards = []
    if not cards:
        return redirect("/")
    c = random.choice(cards)
    return redirect("/video?url=" + quote(c["url"], safe=""))


@app.route("/video")
def video():
    video_url = (request.args.get("url") or "").strip()
    if not video_url:
        return render("Error", render_template_string(ERROR_BODY, message="No URL")), 400
    video_url = video_url.split("#")[0]
    try:
        stream = client.get_stream_url(video_url)
        if not stream:
            return render("Error", render_template_string(
                ERROR_BODY, message="Could not find stream for this video")), 404
        body = render_template_string(
            PLAYER_BODY,
            proxy_src=_proxy_url(stream),
            video_url=video_url,
            title_text=_slug_to_title(video_url),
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


@app.route("/reset")
def reset_session():
    if ADMIN_KEY and request.args.get("key") != ADMIN_KEY:
        return "forbidden", 403
    _cookie_del()
    client.logged_in = False
    client.session = None
    client._cookie_ts = 0.0
    return "session reset — next request will login once"


application = app

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "5000")), debug=False)
