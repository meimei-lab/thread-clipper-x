#!/usr/bin/env python3
"""ThreadClipperX: fetch an X post/thread and clip media to text records.

Derived from nyanshiba/muse-tan x_thread (MIT), audited and cut down by
MeiMei, developed with Muse. The engine is plain HTTPS only, to a fixed
host list (no auth, no login, no API key):

  - api.fxtwitter.com (FxEmbed mirror, primary route since v1.04.0: the
    syndication endpoint closed with HTTP 403 on 2026-12-19)
  - api.vxtwitter.com (VxTwitter mirror, manual/proposal fallback only)
  - cdn.syndication.twimg.com/tweet-result (manual --route syndication
    only; never auto-tried)
  - x.com status pages (unauthenticated HTML) only as an ID index and as
    the source for note-tweet/article full text on the syndication route.
    Raw HTML never leaves this script.
  - pbs.twimg.com / video.twimg.com for media bodies and caption tracks
    (mirror-supplied media URLs are host-validated before fetching)
  - api.github.com only for the rare update check (see below); no post
    ID is sent there.

Mirror routes are unofficial third-party dependencies: the post ID and
the caller's IP address go to the mirror operator, and the route may
stop without notice. Route switching is manual with a proposal: on a
route-side failure of the primary route the tool stops and asks the
agent to consult the owner, unless --allow-route-fallback records the
household's standing permission. An update check against this tool's
own GitHub repository fires only after the main route has been failing
for at least 14 days (then at most weekly); it never self-updates.

Features (same numbering as the original):
  1. Whole tree: walk up via in_reply_to_status_id_str to the root, then
     extend down along the author's self-reply chain.
  2. Replies by others, separated from the thread body.
  3. Quoted posts, followed until no new quote appears.
  4. Note tweets: full text recovered from the page HTML, t.co expanded.

With --media, photos and videos are fetched only into a private temporary
session. Videos are reduced to a timestamped contact sheet and the MP4 is
deleted immediately. After reading the temporary images and writing a text
record, run --cleanup <session-dir>; cleanup verifies that the session is
gone. No X image or video is retained by design.

Usage:
  threadclipperx.py <status-url | post-id> [--json] [--mode thread|post] [--media]
  threadclipperx.py --cleanup /tmp/threadclipperx-... 

Exit codes: 0 ok, 2 bad target, 3 start post unavailable (post-side),
4 fetch failed (route-side), 5 route-switch proposal (consult the owner).
Debug: X_THREAD_DEBUG=1 appends diagnostics to $X_THREAD_LOG
(default /tmp/x-thread.log) and the rendered digest to $X_THREAD_RENDER
(default /tmp/x-thread-render.txt).
"""

import argparse
import base64
import html as htmlmod
import http.client
import json
import math
import os
import re
import secrets
import shlex
import signal
import shutil
import subprocess
import tempfile
import sys
import time
import urllib.request
import urllib.error
from urllib.parse import urlparse, parse_qs, unquote, urljoin

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
CDN_HOST = "cdn.syndication.twimg.com"
MAX_HOPS = 12
SYND_TIMEOUT = 10
PAGE_TIMEOUT = 20

STATUS_URL = re.compile(
    r"https?://(?:www\.|mobile\.|m\.)?(?:x|twitter)\.com/(?:i/web/status|([^/]+)/status(?:es)?)/(\d+)"
)
MIRROR_HOST = re.compile(r"^(?:api\.)?(?:fxtwitter|vxtwitter)\.com$")
REST_ID_RE = re.compile(r'\\?"rest_id\\?":\\?"(\d{15,20})\\?"')
CONVERSATION_RE = re.compile(r"conversationthread-(\d{15,20})")
FALLBACK_ID_RE = re.compile(r"\b2\d{18}\b")
TEXT_RE = re.compile(r'"text":"((?:[^"\\]|\\.)*)"')
EXPANDED_RE = re.compile(r'"expanded_url":"((?:[^"\\]|\\.)*)"[^{}]{0,240}?"url":"((?:[^"\\]|\\.)*)"')
EXPANDED_RE_REV = re.compile(r'"url":"((?:[^"\\]|\\.)*)"[^{}]{0,240}?"expanded_url":"((?:[^"\\]|\\.)*)"')


def dlog(line: str) -> None:
    if os.environ.get("X_THREAD_DEBUG") != "1":
        return
    path = os.environ.get("X_THREAD_LOG", "/tmp/x-thread.log")
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} {line}\n")
    except OSError:
        pass


def id_cmp_key(post_id: str):
    # Snowflake IDs exceed float/int53 safety in some languages. Python ints
    # are exact, but keep the original length-then-lexicographic rule so the
    # ordering matches the reference implementation bit for bit.
    return (len(post_id), post_id)


def status_target(url: str):
    """Return (author, start_id) for direct, mirror and oembed URLs."""
    url = url.strip()
    m = STATUS_URL.search(url)
    if m:
        return m.group(1), m.group(2)
    try:
        u = urlparse(url)
    except ValueError:
        return None
    if u.hostname and MIRROR_HOST.match(u.hostname):
        m = re.match(r"^/([^/]+)/status(?:es)?/(\d+)", u.path)
        if m:
            return m.group(1), m.group(2)
        return None
    if u.hostname == "publish.twitter.com":
        inner = parse_qs(u.query).get("url", [None])[0]
        if inner:
            m = STATUS_URL.search(inner.strip())
            if m:
                return m.group(1), m.group(2)
    if re.fullmatch(r"\d{5,25}", url.strip()):
        return None, url.strip()
    return None

# --- transport ---------------------------------------------------------------
# The original chains its syndication calls over a single keep-alive
# connection, and the pages arrive over the host fetch, so a whole thread
# costs about two TCP connections (NAT-friendly by design). urllib has no
# connection pool (every urlopen is a fresh TCP+TLS session), so this port
# keeps one http.client connection per host instead: one persistent
# connection for the syndication host, one for x.com. Calls stay
# serialized, one at a time, in order, as in the original.
#
# The environment's HTTPS proxy is honored with an explicit CONNECT
# tunnel. A plain direct TLS connection from some sandboxes fails, so
# the tunnel setup is deliberate; with no proxy configured the same code
# connects directly.
#
# There is deliberately no direct-network mode in ThreadClipperX.


class ResponseTooLarge(ValueError):
    pass


class KeepAliveHTTPS:
    """One reusable HTTPS connection to a single host, proxy-aware."""

    def __init__(self, host: str, timeout: float):
        self.host = host
        self.timeout = timeout
        self.conn = None

    def _open(self):
        proxy = None
        if not urllib.request.proxy_bypass(self.host):
            proxies = urllib.request.getproxies()
            proxy = proxies.get("https") or proxies.get("http")
        if proxy:
            pu = urlparse(proxy if "://" in proxy else f"http://{proxy}")
            conn = http.client.HTTPSConnection(
                pu.hostname, pu.port or 80, timeout=self.timeout
            )
            headers = {}
            if pu.username:
                raw = f"{unquote(pu.username)}:{unquote(pu.password or '')}".encode()
                headers["Proxy-Authorization"] = (
                    "Basic " + base64.b64encode(raw).decode()
                )
            conn.set_tunnel(self.host, 443, headers=headers)
        else:
            conn = http.client.HTTPSConnection(
                self.host, 443, timeout=self.timeout
            )
        conn.connect()
        dlog(f"connect {self.host}")
        self.conn = conn

    def close(self):
        if self.conn is not None:
            try:
                self.conn.close()
            except Exception:
                pass
            self.conn = None

    def get(self, path: str, headers: dict, max_bytes: int = 8 * 1024 * 1024):
        """GET path on this host. Return (status, headers, body bytes).

        Same-host redirects are followed (up to 5), matching the old
        urllib behaviour. Raises on transport failure after one retry
        on a fresh connection, which also covers stale keep-alive
        connections dropped by the server.
        """
        for _hop in range(6):
            status, resp_headers, body = self._get_once(path, headers, max_bytes)
            location = resp_headers.get("location") if resp_headers else None
            if status not in (301, 302, 303, 307, 308) or not location:
                return status, resp_headers, body
            lu = urlparse(urljoin(f"https://{self.host}{path}", location))
            if lu.scheme != "https" or lu.hostname != self.host:
                return status, resp_headers, body
            path = lu.path or "/"
            if lu.query:
                path += "?" + lu.query
        return status, resp_headers, body

    def _get_once(self, path: str, headers: dict, max_bytes: int):
        for attempt in range(2):
            try:
                if self.conn is None:
                    self._open()
                self.conn.request("GET", path, headers=headers)
                res = self.conn.getresponse()
                length = res.headers.get("content-length")
                if length and length.isdigit() and int(length) > max_bytes:
                    raise ResponseTooLarge(f"response exceeds {max_bytes} bytes")
                body = res.read(max_bytes + 1)
                if len(body) > max_bytes:
                    raise ResponseTooLarge(f"response exceeds {max_bytes} bytes")
                out = (res.status, res.headers, body)
                if res.will_close:
                    self.close()
                return out
            except ResponseTooLarge:
                self.close()
                raise
            except Exception:
                self.close()
                if attempt == 1:
                    raise
        raise RuntimeError("unreachable")


SYND_CLIENT = KeepAliveHTTPS(CDN_HOST, SYND_TIMEOUT)
PAGE_CLIENT = KeepAliveHTTPS("x.com", PAGE_TIMEOUT)
MEDIA_CLIENT = KeepAliveHTTPS("pbs.twimg.com", 60)
VIDEO_CLIENT = KeepAliveHTTPS("video.twimg.com", 60)
FX_CLIENT = KeepAliveHTTPS("api.fxtwitter.com", 20)
VX_CLIENT = KeepAliveHTTPS("api.vxtwitter.com", 20)
GITHUB_CLIENT = KeepAliveHTTPS("api.github.com", 10)

ROUTE = "fx"
ALLOW_ROUTE_FALLBACK = False
ROUTE_USED = None
ROUTE_NOTES = []
UPDATE_NOTICE = None

MEDIA_ENABLED = False
MEDIA_ACCURACY = 1
MEDIA_SESSION_DIR = None
MEDIA_VARIANT = "small"
ASR_COMMAND = None
MEDIA_MAX_FILES = 20
MEDIA_MAX_VIDEOS = 4
MEDIA_MAX_BYTES = 20 * 1024 * 1024
SYND_MAX_BYTES = 2 * 1024 * 1024
PAGE_MAX_BYTES = 8 * 1024 * 1024
VIDEO_MAX_BYTES = 20 * 1024 * 1024
VIDEO_MAX_SECONDS = 600
MIRROR_MAX_BYTES = 4 * 1024 * 1024
VERSION = "1.04.2"
LAST_UPDATED = "2026-12-19"  # internal: update-check judgement only


class Syndication:
    def fetch(self, post_id: str):
        """Return the tweet JSON dict, {'__status': ...} for HTTP errors,
        or None for transport/parse failures."""
        path = f"/tweet-result?id={post_id}&lang=en&token=0"
        try:
            status, _headers, body = SYND_CLIENT.get(
                path,
                headers={"user-agent": USER_AGENT, "accept": "application/json"}, max_bytes=SYND_MAX_BYTES,
            )
        except Exception:
            return {"__status": "transport", "reason_category": "route"}
        if status != 200:
            category = "post" if status in (401, 403, 404, 410) else "route"
            return {"__status": status, "reason_category": category}
        text = body.decode("utf-8", "replace")
        if len(text) <= 2:
            return {"__status": "empty", "reason_category": "post"}
        try:
            data = json.loads(text)
        except Exception:
            return {"__status": "parse", "reason_category": "route"}
        if isinstance(data, dict) and (
            data.get("__typename") == "TweetTombstone" or "tombstone" in data
        ):
            return {"__status": "tombstone", "reason_category": "post"}
        if (
            not isinstance(data, dict)
            or not isinstance(data.get("id_str"), str)
            or not data["id_str"].isdigit()
        ):
            return {"__status": "unexpected", "reason_category": "route"}
        return data


SYND = Syndication()

class FetchFailure(Exception):
    """Start-post fetch failure with post/route category and route name."""

    def __init__(self, category: str, route: str, status=None):
        super().__init__(category)
        self.category = category if category in ("post", "route") else "route"
        self.route = route
        self.status = status


def _is_post_envelope(body: bytes, status: int) -> bool:
    """True when a 401/403 body is the mirror's own JSON error envelope
    (matching code plus message/reason), i.e. a genuine post-side refusal
    such as a protected account. A blanket route closure (bare
    {"error": "Forbidden."}, an HTML challenge page, ...) has no such
    envelope and must classify route-side so the exit-5 proposal,
    fallback, and update check still fire if a mirror closes."""
    try:
        data = json.loads(body.decode("utf-8", "replace"))
    except Exception:
        return False
    return (isinstance(data, dict) and data.get("code") == status
            and bool(data.get("message") or data.get("reason")))


def _mirror_get(client, path: str):
    """GET JSON from a fixed mirror host. Return (data, category, status).

    category is None on success; "post" for 404/410 and for 401/403 with
    the mirror's own error envelope; else "route".
    Same-host redirects only (KeepAliveHTTPS), bounded read.
    """
    try:
        status, _headers, body = client.get(
            path,
            headers={"user-agent": "ThreadClipperX/" + VERSION,
                     "accept": "application/json"},
            max_bytes=MIRROR_MAX_BYTES,
        )
    except Exception:
        return None, "route", "transport"
    if status != 200:
        if status in (404, 410):
            return None, "post", status
        if status in (401, 403) and _is_post_envelope(body, status):
            return None, "post", status
        return None, "route", status
    try:
        data = json.loads(body.decode("utf-8", "replace"))
    except Exception:
        return None, "route", "parse"
    if not isinstance(data, dict):
        return None, "route", "unexpected"
    return data, None, status


def fx_fetch(path: str):
    data, category, status = _mirror_get(FX_CLIENT, path)
    if category is None and data.get("code") not in (200, None):
        code = data.get("code")
        if code in (404, 410) or (
                code in (401, 403)
                and (data.get("message") or data.get("reason"))):
            category = "post"
        else:
            category = "route"
        return None, category, code
    return data, category, status


def vx_fetch(post_id: str):
    data, category, status = _mirror_get(VX_CLIENT, f"/i/status/{post_id}")
    if category is None and not str(data.get("tweetID") or "").isdigit():
        return None, "route", "unexpected"
    return data, category, status


# --- update check ------------------------------------------------------------
# Fires only when the main (fx) route has been failing route-side for at
# least 14 days since the first recorded failure, then at most weekly.
# Target is this tool's own repository only; no post ID is sent. Every
# failure here is silent and never masks the original error. The tool
# never updates itself; it asks the agent to consult the owner.

UPDATE_REPO_PATH = "/repos/meimei-lab/thread-clipper-x"
UPDATE_FIRST_DELAY = 14 * 86400
UPDATE_RECHECK_DELAY = 7 * 86400


def _state_path() -> str:
    base = os.environ.get("XDG_CACHE_HOME") or os.path.join(
        os.path.expanduser("~"), ".cache")
    return os.path.join(base, "threadclipperx", "state.json")


def _load_state(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_state(path: str, state: dict) -> None:
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(state, fh)
        os.replace(tmp, path)
    except Exception:
        pass


def _version_tuple(text):
    m = re.search(r"(\d+)\.(\d+)\.(\d+)", str(text or ""))
    return tuple(int(x) for x in m.groups()) if m else None


def _parse_version_constant(text: str):
    m = re.search(r'^VERSION = "([0-9.]+)"', text or "", re.M)
    return m.group(1) if m else None


def _fetch_latest_version():
    """Latest release/tag version string from the fixed repo, or None.

    Falls back to the VERSION constant on main so the check still works
    while the repo has no release/tag for the newest version."""
    for path, key in ((UPDATE_REPO_PATH + "/releases/latest", "tag_name"),
                      (UPDATE_REPO_PATH + "/tags?per_page=1", None),
                      (UPDATE_REPO_PATH + "/contents/bin/threadclipperx.py",
                       "content")):
        try:
            status, _h, body = GITHUB_CLIENT.get(
                path,
                headers={"user-agent": "ThreadClipperX/" + VERSION,
                         "accept": "application/vnd.github+json"},
                max_bytes=512 * 1024,
            )
        except Exception:
            return None
        if status == 404 and key:
            continue
        if status != 200:
            return None
        try:
            data = json.loads(body.decode("utf-8", "replace"))
        except Exception:
            return None
        if key == "content":
            if isinstance(data, dict) and data.get("content"):
                try:
                    text = base64.b64decode(data["content"]).decode(
                        "utf-8", "replace")
                except Exception:
                    return None
                return _parse_version_constant(text)
            return None
        if key:
            return data.get(key) if isinstance(data, dict) else None
        if isinstance(data, list) and data and isinstance(data[0], dict):
            return data[0].get("name")
        continue
    return None


def _last_updated_epoch(text=None):
    try:
        return time.mktime(time.strptime(text or LAST_UPDATED, "%Y-%m-%d"))
    except Exception:
        return None


def note_main_route_failure(now=None, state_path=None, fetch_latest=None,
                            last_updated=None):
    """Record an fx route-side failure; return an update notice or None.

    Eligible once the route has been failing for 14 days, or this copy
    itself is at least 14 days past its LAST_UPDATED date (so households
    that only hit the failure late still get told during a busy fix
    period); the state file still rate-limits checks to weekly.
    Injectable clock/state/fetcher for offline tests.
    """
    now = time.time() if now is None else now
    path = state_path or _state_path()
    state = _load_state(path)
    first = state.get("first_main_route_failure")
    if not isinstance(first, (int, float)):
        first = now
        state["first_main_route_failure"] = now
        _save_state(path, state)
    updated = _last_updated_epoch(last_updated)
    stale_copy = updated is not None and now - updated >= UPDATE_FIRST_DELAY
    if now - first < UPDATE_FIRST_DELAY and not stale_copy:
        return None
    last = state.get("last_update_check")
    if isinstance(last, (int, float)) and now - last < UPDATE_RECHECK_DELAY:
        return None
    state["last_update_check"] = now
    _save_state(path, state)
    latest = (fetch_latest or _fetch_latest_version)()
    latest_t = _version_tuple(latest)
    if latest_t and latest_t > _version_tuple(VERSION):
        return (
            f"ThreadClipperX {latest} is available (this copy is {VERSION}); "
            "the main route is failing and this copy may be out of date. "
            "Consult "
            "the owner about updating from "
            "https://github.com/meimei-lab/thread-clipper-x — do not "
            "self-update."
        )
    return None


def note_main_route_success(state_path=None) -> None:
    path = state_path or _state_path()
    state = _load_state(path)
    if "first_main_route_failure" in state:
        state.pop("first_main_route_failure", None)
        _save_state(path, state)


def fetch_page(post_id: str, author: str) -> str:
    return fetch_page_status(post_id, author)[0]


def fetch_page_status(post_id: str, author: str):
    """Fetch status page HTML and HTTP status (0 on transport failure)."""
    path = f"/{author}/status/{post_id}"
    try:
        status, headers, body = PAGE_CLIENT.get(
            path,
            headers={
                "user-agent": USER_AGENT,
                "accept": "text/html,application/xhtml+xml,*/*;q=0.8",
                "accept-language": "en",
            }, max_bytes=PAGE_MAX_BYTES,
        )
    except Exception:
        return "", 0
    if status != 200:
        return "", status
    ct = (headers.get("content-type") or "").lower()
    if ct and "html" not in ct:
        return "", status
    return body.decode("utf-8", "replace"), status


# --- payload shaping ---------------------------------------------------------


def links_of(j) -> list:
    out = []
    entities = (j or {}).get("entities") or {}
    for e in list(entities.get("urls") or []) + list(entities.get("media") or []):
        if not isinstance(e, dict):
            continue
        expanded = e.get("expanded_url") or e.get("media_url_https")
        if e.get("url") and expanded:
            out.append({"tco": e["url"], "url": expanded})
    return out


def media_of(j) -> list:
    """Photo/video descriptors from a syndication payload.

    Only fixed X media hosts are accepted. Video bodies use MP4 variants;
    the HLS playlist URL is kept only to look for caption tracks.
    """
    out = []
    for m in (j or {}).get("mediaDetails") or []:
        if not isinstance(m, dict):
            continue
        kind = m.get("type")
        info = m.get("original_info") or {}
        if kind == "photo":
            url = m.get("media_url_https")
            if url and urlparse(url).hostname == "pbs.twimg.com":
                out.append({"type": "photo", "url": url,
                            "width": info.get("width"), "height": info.get("height")})
        elif kind in ("video", "animated_gif"):
            vi = m.get("video_info") or {}
            variants = []
            hls_url = None
            for v in vi.get("variants") or []:
                if not isinstance(v, dict):
                    continue
                if v.get("content_type") == "application/x-mpegURL":
                    url = v.get("url") or ""
                    u = urlparse(url)
                    if u.scheme == "https" and u.hostname == "video.twimg.com":
                        hls_url = url
                    continue
                if v.get("content_type") != "video/mp4":
                    continue
                url = v.get("url") or ""
                u = urlparse(url)
                if u.scheme != "https" or u.hostname != "video.twimg.com":
                    continue
                dims = re.search(r"/(\d+)x(\d+)/", u.path)
                variants.append({
                    "url": url,
                    "bitrate": v.get("bitrate") or 0,
                    "width": int(dims.group(1)) if dims else None,
                    "height": int(dims.group(2)) if dims else None,
                })
            if variants:
                out.append({
                    "type": "video" if kind == "video" else "gif",
                    "width": info.get("width"), "height": info.get("height"),
                    "duration_millis": vi.get("duration_millis"),
                    "variants": variants,
                    "hls_url": hls_url,
                    "poster_url": m.get("media_url_https"),
                })
    return out


# Backwards-compatible name for internal callers/tests.
def photos_of(j) -> list:
    return [m for m in media_of(j) if m["type"] == "photo"]

def expand_links(text: str, links: list) -> str:
    out = text
    for link in sorted(links, key=lambda l: -len(l["tco"])):
        if link["tco"] in out:
            out = out.replace(link["tco"], link["url"])
    return out


def to_tweet(j) -> dict:
    quoted = (j or {}).get("quoted_tweet") or {}
    quotes = []
    if quoted.get("id_str"):
        quotes.append(
            {
                "id": str(quoted["id_str"]),
                "author": (quoted.get("user") or {}).get("screen_name") or "?",
                "favorite_count": quoted.get("favorite_count")
                if isinstance(quoted.get("favorite_count"), int)
                else None,
                "text": quoted.get("text") or "",
                "is_article": bool(quoted.get("article")),
                "article_title": (quoted.get("article") or {}).get("title"),
                "article_preview": (quoted.get("article") or {}).get("preview_text"),
                "links": links_of(quoted),
                "media": media_of(quoted),
            }
        )
    article = (j or {}).get("article") or {}
    return {
        "id": j["id_str"],
        "author": (j.get("user") or {}).get("screen_name") or "?",
        "created_at": j.get("created_at"),
        "favorite_count": j.get("favorite_count")
        if isinstance(j.get("favorite_count"), int)
        else None,
        "text": j.get("text") or "",
        "is_note": "note_tweet" in j,
        "is_article": bool(article),
        "article_title": article.get("title"),
        "article_preview": article.get("preview_text"),
        "full_text": None,
        "parent": j.get("in_reply_to_status_id_str") or None,
        "quotes": quotes,
        "links": links_of(j),
        "media": media_of(j),
    }


def _valid_media_url(url, host):
    if not isinstance(url, str):
        return None
    u = urlparse(url)
    return url if u.scheme == "https" and u.hostname == host else None


def _fx_media(s: dict) -> list:
    """Media descriptors from an FxEmbed status. Host-validated."""
    out = []
    media = (s or {}).get("media") or {}
    items = media.get("all") if isinstance(media, dict) else None
    if not isinstance(items, list):
        items = []
        if isinstance(media, dict):
            for key in ("photos", "videos"):
                if isinstance(media.get(key), list):
                    items += media[key]
    for m in items:
        if not isinstance(m, dict):
            continue
        kind = m.get("type")
        if kind == "photo":
            url = _valid_media_url(m.get("url"), "pbs.twimg.com")
            if url:
                out.append({"type": "photo", "url": url,
                            "width": m.get("width"), "height": m.get("height")})
        elif kind in ("video", "gif", "animated_gif"):
            variants, hls_url = [], None
            for f in m.get("formats") or []:
                if not isinstance(f, dict):
                    continue
                url = _valid_media_url(f.get("url"), "video.twimg.com")
                if not url:
                    continue
                if f.get("container") == "m3u8":
                    hls_url = url
                elif f.get("container") == "mp4":
                    dims = re.search(r"/(\d+)x(\d+)/", urlparse(url).path)
                    variants.append({
                        "url": url, "bitrate": f.get("bitrate") or 0,
                        "width": int(dims.group(1)) if dims else None,
                        "height": int(dims.group(2)) if dims else None,
                    })
            if not variants:
                url = _valid_media_url(m.get("url"), "video.twimg.com")
                if url and ".mp4" in urlparse(url).path:
                    variants.append({"url": url, "bitrate": 0,
                                     "width": m.get("width"),
                                     "height": m.get("height")})
            if variants:
                duration = m.get("duration")
                out.append({
                    "type": "gif" if kind in ("gif", "animated_gif") else "video",
                    "width": m.get("width"), "height": m.get("height"),
                    "duration_millis": int(duration * 1000)
                    if isinstance(duration, (int, float)) else None,
                    "variants": variants, "hls_url": hls_url,
                    "poster_url": _valid_media_url(m.get("thumbnail_url"),
                                                   "pbs.twimg.com"),
                })
    return out


def _article_entity(entity_map, key):
    if isinstance(entity_map, dict):
        for k in (key, str(key)):
            if isinstance(entity_map.get(k), dict):
                return entity_map[k]
    elif isinstance(entity_map, list):
        for entry in entity_map:
            if isinstance(entry, dict) and str(entry.get("key")) == str(key):
                value = entry.get("value")
                return value if isinstance(value, dict) else entry
    return None


def _atomic_block_text(block, entity_map):
    """Render an atomic Draft.js block via its entity, or None to skip."""
    for rng in block.get("entityRanges") or []:
        if not isinstance(rng, dict):
            continue
        ent = _article_entity(entity_map, rng.get("key"))
        if not ent:
            continue
        etype = str(ent.get("type") or "").upper()
        data = ent.get("data") if isinstance(ent.get("data"), dict) else {}
        if "CODE" in etype:
            code = next((data[k] for k in ("code", "text", "content")
                         if isinstance(data.get(k), str) and data[k].strip()),
                        None)
            if code:
                lang = data.get("language")
                fence = lang if isinstance(lang, str) and lang.isalnum() else ""
                return f"```{fence}\n{code.rstrip()}\n```"
            continue
        if etype == "MARKDOWN":
            md = next((data[k] for k in ("markdown", "text", "content")
                       if isinstance(data.get(k), str) and data[k].strip()),
                      None)
            if md:
                return md.strip()
            continue
        if etype in ("MEDIA", "IMAGE", "VIDEO", "GIF", "PHOTO"):
            caption = next((data[k] for k in ("caption", "alt", "altText")
                            if isinstance(data.get(k), str) and data[k].strip()),
                           None)
            return f"[media: {caption.strip()}]" if caption else "[media]"
        if etype in ("DIVIDER", "HORIZONTAL_RULE"):
            return "---"
    return None


def _render_article_blocks(blocks, entity_map=None):
    """Draft.js blocks -> markdown-ish text (headings, lists, quotes, code)."""
    if not isinstance(blocks, list):
        return None
    parts = []
    pending_list = []   # (ordered, text) run, flushed as one block
    pending_code = []

    def flush():
        if pending_list:
            lines = []
            n = 0
            for ordered, text in pending_list:
                if ordered:
                    n += 1
                    lines.append(f"{n}. {text}")
                else:
                    lines.append(f"- {text}")
            parts.append("\n".join(lines))
            pending_list.clear()
        if pending_code:
            parts.append("```\n" + "\n".join(pending_code) + "\n```")
            pending_code.clear()

    for b in blocks:
        if not isinstance(b, dict):
            continue
        btype = b.get("type") or "unstyled"
        text = b.get("text") if isinstance(b.get("text"), str) else ""
        if btype == "atomic":
            flush()
            rendered = _atomic_block_text(b, entity_map)
            if rendered:
                parts.append(rendered)
            continue
        if not text.strip():
            continue
        if btype in ("unordered-list-item", "list-item"):
            if pending_code:
                flush()
            pending_list.append((False, text.strip()))
        elif btype == "ordered-list-item":
            if pending_code:
                flush()
            pending_list.append((True, text.strip()))
        elif btype == "code-block":
            if pending_list:
                flush()
            pending_code.append(text.rstrip())
        else:
            flush()
            if btype.startswith("header-"):
                level = {"header-one": 1, "header-two": 2,
                         "header-three": 3, "header-four": 4,
                         "header-five": 5, "header-six": 6}.get(btype, 2)
                parts.append("#" * level + " " + text.strip())
            elif btype == "blockquote":
                parts.append("\n".join("> " + ln for ln in text.splitlines()))
            else:
                parts.append(text)
    flush()
    body = "\n\n".join(parts).strip()
    return body or None


def _article_fields(article):
    """(title, preview, body) from a mirror article object, any shape."""
    if not isinstance(article, dict):
        return None, None, None
    title = article.get("title")
    preview = article.get("preview_text") or article.get("preview")
    body = None
    for key in ("plain_text", "body", "content", "text"):
        v = article.get(key)
        if isinstance(v, str) and v.strip():
            body = v
            break
    if body is None:
        # FxEmbed v2 carries the Draft.js document at content.blocks
        # with content.entityMap for atomic (media/code) blocks.
        content = article.get("content")
        if isinstance(content, dict):
            body = _render_article_blocks(content.get("blocks"),
                                          content.get("entityMap"))
    if body is None:
        body = _render_article_blocks(article.get("blocks"),
                                      article.get("entityMap"))
    if body and title and title.strip() not in body:
        body = f"# {title.strip()}\n\n{body}"
    return title, preview, body


def _fx_parent(s: dict):
    v = s.get("replying_to_status")
    if str(v or "").isdigit():
        return str(v)
    rt = s.get("replying_to")
    if isinstance(rt, dict) and str(rt.get("status") or "").isdigit():
        return str(rt["status"])
    return None


def fx_to_tweet(s: dict) -> dict:
    """Map an FxEmbed status object to the internal post dict."""
    quote = s.get("quote") if isinstance(s.get("quote"), dict) else None
    quotes = []
    if quote and str(quote.get("id") or "").isdigit():
        qt = fx_to_tweet(quote)
        quotes.append({
            "id": qt["id"], "author": qt["author"],
            "favorite_count": qt["favorite_count"], "text": qt["text"],
            "is_article": qt["is_article"],
            "article_title": qt["article_title"],
            "article_preview": qt["article_preview"],
            "full_text": qt["full_text"],
            "links": qt["links"], "media": qt["media"],
            "nested_quotes": qt["quotes"],
        })
    title, preview, body = _article_fields(s.get("article"))
    text = s.get("text") or ""
    # FxEmbed text is already the full note text (t.co expanded), so a
    # note post needs no page completion; mark it completed to avoid a
    # false uncompleted-longform note.
    full_text = body
    if full_text is None and s.get("is_note_tweet") and text:
        full_text = text
    return {
        "id": str(s.get("id")),
        "author": (s.get("author") or {}).get("screen_name") or "?",
        "created_at": s.get("created_at"),
        "favorite_count": s.get("likes") if isinstance(s.get("likes"), int) else None,
        "text": text,
        "is_note": bool(s.get("is_note_tweet")),
        "is_article": bool(s.get("article")),
        "article_title": title,
        "article_preview": preview,
        "full_text": full_text,
        "parent": _fx_parent(s),
        "quotes": quotes,
        "links": [],
        "media": _fx_media(s),
    }


def _vx_media(d: dict) -> list:
    out = []
    for m in d.get("media_extended") or []:
        if not isinstance(m, dict):
            continue
        kind = m.get("type")
        size = m.get("size") or {}
        if kind == "image":
            url = _valid_media_url(m.get("url"), "pbs.twimg.com")
            if url:
                out.append({"type": "photo", "url": url,
                            "width": size.get("width"),
                            "height": size.get("height")})
        elif kind in ("video", "gif"):
            url = _valid_media_url(m.get("url"), "video.twimg.com")
            if url and ".mp4" in urlparse(url).path:
                out.append({
                    "type": kind, "width": size.get("width"),
                    "height": size.get("height"),
                    "duration_millis": m.get("duration_millis"),
                    "variants": [{"url": url, "bitrate": 0,
                                  "width": size.get("width"),
                                  "height": size.get("height")}],
                    "hls_url": None,
                    "poster_url": _valid_media_url(m.get("thumbnail_url"),
                                                   "pbs.twimg.com"),
                })
    return out


def vx_to_tweet(d: dict) -> dict:
    """Map a VxTwitter payload to the internal post dict."""
    quotes = []
    qrt = d.get("qrt") if isinstance(d.get("qrt"), dict) else None
    if qrt and str(qrt.get("tweetID") or "").isdigit():
        qt = vx_to_tweet(qrt)
        quotes.append({
            "id": qt["id"], "author": qt["author"],
            "favorite_count": qt["favorite_count"], "text": qt["text"],
            "is_article": qt["is_article"],
            "article_title": qt["article_title"],
            "article_preview": qt["article_preview"],
            "full_text": qt["full_text"],
            "links": qt["links"], "media": qt["media"],
            "nested_quotes": qt["quotes"],
        })
    title, preview, body = _article_fields(d.get("article"))
    return {
        "id": str(d.get("tweetID")),
        "author": d.get("user_screen_name") or "?",
        "created_at": d.get("date"),
        "favorite_count": d.get("likes") if isinstance(d.get("likes"), int) else None,
        "text": d.get("text") or "",
        "is_note": False,
        "is_article": bool(d.get("article")),
        "article_title": title,
        "article_preview": preview,
        "full_text": body,
        "parent": str(d["replyingToID"])
        if str(d.get("replyingToID") or "").isdigit() else None,
        "quotes": quotes,
        "links": [],
        "media": _vx_media(d),
    }


def candidates_in(html: str, known: set, min_id: str) -> list:
    primary = REST_ID_RE.findall(html) + CONVERSATION_RE.findall(html)
    found = list(dict.fromkeys(primary))
    if found:
        return sorted(
            (c for c in found if id_cmp_key(c) > id_cmp_key(min_id) and c not in known),
            key=id_cmp_key,
        )
    return sorted(
        (
            c
            for c in dict.fromkeys(FALLBACK_ID_RE.findall(html))
            if id_cmp_key(c) > id_cmp_key(min_id) and c not in known
        ),
        key=id_cmp_key,
    )


# --- note full text ----------------------------------------------------------

_norm_re = re.compile(r"\s+")


def norm(s: str) -> str:
    return _norm_re.sub(" ", s).strip()


def json_str(raw: str):
    try:
        v = json.loads(f'"{raw}"')
        return v if isinstance(v, str) else None
    except Exception:
        return None


def decode_json_strings(html: str) -> list:
    neutral = html.replace('"text":"', '""')
    return list(dict.fromkeys(_decode_json_strings(html) + _decode_json_strings(
        neutral.replace('\\"', '"').replace("\\\\", "\\"))))


def _decode_json_strings(unescaped: str) -> list:
    out = []
    for m in TEXT_RE.finditer(unescaped):
        v = json_str(m.group(1))
        if v is not None:
            out.append(v)
    return out


def note_key(text: str) -> str:
    normalized = norm(text)
    normalized = re.sub(r"\s*https?://t\.co/\w+\s*$", "", normalized, flags=re.I)
    normalized = re.sub(r"…\s*$", "", normalized).strip()
    return normalized[:120]


def _note_body(s: str) -> str:
    s = re.sub(r"(?:\s*https?://t\.co/\w+)+\s*$", "", s, flags=re.I)
    s = re.sub(r"…\s*$", "", s)
    s = re.sub(r"(?:\s*https?://t\.co/\w+)+\s*$", "", s, flags=re.I)
    return norm(s)


def note_full_text(html: str, truncated: str, is_reply: bool = False):
    all_texts = decode_json_strings(html)
    if not all_texts:
        return None
    key = note_key(truncated)
    if len(key) < 40:
        return None
    texts = [t for t in all_texts if len(_note_body(t)) > len(_note_body(truncated))]
    starts = [t for t in texts if norm(t).startswith(key)]
    if not starts:
        starts = [t for t in texts if norm(htmlmod.unescape(t)).startswith(norm(htmlmod.unescape(key)))]
    if not starts and is_reply:
        stripped = re.sub(r"^(@\w+\s+)+", "", truncated)
        if stripped != truncated:
            key2 = note_key(stripped)
            if len(key2) >= 40:
                texts2 = [t for t in all_texts if len(_note_body(t)) > len(_note_body(stripped))]
                starts = [t for t in texts2 if norm(t).startswith(key2)]
                if not starts:
                    starts = [t for t in texts2 if norm(htmlmod.unescape(t)).startswith(norm(htmlmod.unescape(key2)))]
    if not starts:
        return None
    return max(starts, key=len)


def links_from_html(html: str) -> list:
    out, seen = [], set()
    neutral = html.replace('"expanded_url":"', '""').replace('"url":"', '""')
    for item in _links_from_html(html) + _links_from_html(neutral.replace('\\"', '"').replace("\\\\", "\\")):
        if item["tco"] not in seen:
            seen.add(item["tco"]); out.append(item)
    return out


def _links_from_html(un: str) -> list:
    out, seen = [], set()
    pairs = [(m.group(1), m.group(2)) for m in EXPANDED_RE.finditer(un)]
    pairs += [(m.group(2), m.group(1)) for m in EXPANDED_RE_REV.finditer(un)]
    for raw_url, raw_tco in pairs:
        url = json_str(raw_url)
        tco = json_str(raw_tco)
        if url is None or tco is None or not tco.startswith("https://t.co/"):
            continue
        if tco in seen:
            continue
        seen.add(tco)
        out.append({"tco": tco, "url": url})
    return out


# --- article full text (addition in this port, not in the original) -----------
# Article posts carry only a title and preview in the syndication payload.
# The page HTML embeds the article as Draft.js style content_state blocks,
# so the body can be rebuilt exactly, block by block, in order.


def _extract_json_array(text: str, start: int):
    """Return the JSON array starting at text[start] == '[', bracket matched
    with string awareness, or None."""
    depth = 0
    in_str = False
    esc = False
    for i in range(start, len(text)):
        c = text[i]
        if in_str:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                in_str = False
            continue
        if c == '"':
            in_str = True
        elif c == "[":
            depth += 1
        elif c == "]":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(text[start : i + 1])
                except Exception:
                    return None
    return None


def article_code_blocks(page_html: str) -> list:
    codes = _article_code_blocks(page_html)
    return codes or _article_code_blocks(page_html.replace('\\"', '"').replace("\\\\", "\\"))


def _article_code_blocks(page_html: str) -> list:
    """Code blocks in an article render as x-article-code divs in the page
    HTML, outside content_state. Extract their plain text in order."""
    un = page_html
    codes = []
    for m in re.finditer(r'class="x-article-code group', un):
        pre_start = un.find("<pre", m.start())
        if pre_start < 0:
            continue
        pre_end = un.find("</pre>", pre_start)
        if pre_end < 0:
            continue
        text = htmlmod.unescape(re.sub(r"<[^>]+>", "", un[pre_start:pre_end])).strip()
        if text and text not in codes:
            codes.append(text)
    return codes


def article_full_text(html: str, title, preview):
    return _article_full_text(html, title, preview, html) or _article_full_text(
        html.replace('\\"', '"').replace("\\\\", "\\"), title, preview, html)


def _article_full_text(html: str, title, preview, raw_html=None):
    un = html
    blocks = None
    pos = 0
    while True:
        idx = un.find('"content_state"', pos)
        if idx < 0:
            return None
        bidx = un.find('"blocks":', idx)
        if bidx < 0:
            return None
        start = un.find("[", bidx)
        if start < 0:
            return None
        blocks = _extract_json_array(un, start)
        if blocks:
            texts0 = [b.get("text") or "" for b in blocks if isinstance(b, dict) and b.get("type") != "atomic" and (b.get("text") or "").strip()]
            if texts0 and (not preview or norm("\n\n".join(texts0)).startswith(norm(preview)[:40])):
                break
        pos = idx + 1
    if not blocks:
        return None
    parts = []  # ("text", str) or ("atomic", None) placeholders, in order
    for b in blocks:
        if not isinstance(b, dict):
            continue
        btype = b.get("type") or "unstyled"
        text = b.get("text") or ""
        if btype == "atomic":
            parts.append(("atomic", None))
            continue
        if not text.strip():
            continue
        parts.append(("text", f"## {text}" if btype.startswith("header") else text))
    texts = [v for kind, v in parts if kind == "text"]
    if not texts:
        return None
    if preview:
        plain = re.sub(r"^## ", "", "\n\n".join(texts), flags=re.M)
        if not norm(plain).startswith(norm(preview)[:40]):
            return None
    # Splice code blocks in. With exactly one, it belongs at the last
    # atomic block (the usual "paste this prompt" position). With several,
    # append them at the end in order rather than guess positions.
    codes = article_code_blocks(raw_html or html)
    atomic_at = [i for i, (kind, _) in enumerate(parts) if kind == "atomic"]
    if len(codes) == 1 and atomic_at:
        parts[atomic_at[-1]] = ("text", f"```\n{codes[0]}\n```")
    elif codes:
        for code in codes:
            parts.append(("text", f"```\n{code}\n```"))
    body = "\n\n".join(v for kind, v in parts if kind == "text")
    if title and norm(title) not in norm(body):
        body = f"# {title}\n\n{body}"
    return body


# --- thread assembly ---------------------------------------------------------


class Thread:
    def __init__(self, start_id: str):
        self.start_id = start_id
        self.posts = []
        self.ancestors = []
        self.replies = []
        self.quoted = []
        self.excluded = 0
        self.start_page_ok = True
        self.uncompleted_longform = 0
        self.media_notes = []
        self.route = None
        self.route_notes = []


def adopt(t: Thread, post: dict, known: set) -> bool:
    if post["author"] == t.posts[0]["author"]:
        if post["parent"] and any(p["id"] == post["parent"] for p in t.posts):
            t.posts.append(post)
            known.add(post["id"])
            return True
    if post["parent"] and post["parent"] in known:
        t.replies.append(post)
        known.add(post["id"])
        return False
    t.excluded += 1
    known.add(post["id"])
    return False


def probe(t: Thread, ids: list, known: set) -> int:
    added = 0
    for post_id in ids:
        j = SYND.fetch(post_id)
        if not j or "__status" in j:
            t.excluded += 1
            known.add(post_id)
            continue
        if adopt(t, to_tweet(j), known):
            added += 1
    return added


def build_syndication(start_id: str) -> Thread:
    t0 = time.time()
    t = Thread(start_id)
    known = set()
    pages = {}

    def load_page(post_id: str, author: str) -> str:
        key = f"{author}/{post_id}"
        if key in pages:
            return pages[key]
        html, status = fetch_page_status(post_id, author)
        marker = re.compile(r'\\?"rest_id\\?":\\?"' + re.escape(post_id) + r'\\?"')
        if status not in (401, 403, 404, 410) and not marker.search(html):
            time.sleep(1.5)
            html2, _status2 = fetch_page_status(post_id, author)
            if html2:
                html = html2
        pages[key] = html
        return html

    # Feature 1, up: walk to the root.
    cur = start_id
    start_reason = "post"
    while cur and cur not in known and len(t.posts) < 500:
        known.add(cur)
        j = SYND.fetch(cur)
        if not j or "__status" in j:
            if cur == start_id and isinstance(j, dict):
                start_reason = j.get("reason_category") or "post"
            t.excluded += 1
            break
        t.posts.append(to_tweet(j))
        cur = t.posts[-1]["parent"]
    if not t.posts:
        raise LookupError(start_reason)
    t.posts.sort(key=lambda p: id_cmp_key(p["id"]))
    dlog(f"up-walk: start={start_id} posts={len(t.posts)} root={t.posts[0]['id']}")

    # Split other authors on the start path out of the body.
    root_author = t.posts[0]["author"]
    t.ancestors = [p for p in t.posts if p["author"] != root_author]
    if t.ancestors:
        t.posts = [p for p in t.posts if p["author"] == root_author]

    # The start page is fetched once here and reused below (down-walk seed,
    # reply enumeration and note completion all read from the same cache).
    start_post = next((p for p in t.posts if p["id"] == start_id), None) or next(
        (p for p in t.ancestors if p["id"] == start_id), None
    )
    start_html = ""
    if start_post:
        start_html = load_page(start_id, start_post["author"])
    t.start_page_ok = bool(re.search(r'\\?"rest_id\\?":\\?"' + re.escape(start_id) + r'\\?"', start_html))

    # Feature 1, down: extend the author's self-chain to its end.
    for hop in range(MAX_HOPS):
        if not t.posts:
            break
        newest = max(t.posts, key=lambda p: id_cmp_key(p["id"]))["id"]
        html = load_page(newest, t.posts[0]["author"])
        cands = candidates_in(html, known, newest)
        if not cands:
            break
        added = probe(t, cands, known)
        dlog(f"hop{hop}: cands={len(cands)} added={added}")
        if not added:
            break
    dlog(f"down-walk: posts={len(t.posts)} replies={len(t.replies)} excluded={t.excluded}")

    # Feature 2: replies visible on the start page.
    if start_html:
        extra = candidates_in(start_html, known, min(known, key=id_cmp_key) if known else "0")
        if extra:
            probe(t, extra, known)

    # Feature 4: complete note tweets from their pages. Article posts take
    # the parallel path added in this port (title and preview only arrive
    # via syndication, the body lives in the page's content_state blocks).
    for p in t.posts + [p for p in t.ancestors if p["id"] == start_id]:
        if p["is_article"]:
            page_html = load_page(p["id"], p["author"])
            full = article_full_text(page_html, p["article_title"], p["article_preview"])
            if full:
                p["full_text"] = full
                dlog(f"article completed: {p['id']} -> {len(full)} chars")
            else:
                t.uncompleted_longform += 1
            continue
        if not p["is_note"]:
            continue
        page_html = load_page(p["id"], p["author"])
        full = note_full_text(page_html, p["text"], is_reply=bool(p.get("parent")))
        if full:
            p["full_text"] = full
            seen = {l["tco"] for l in p["links"]}
            for link in links_from_html(page_html):
                if link["tco"] not in seen:
                    p["links"].append(link)
            dlog(f"note completed: {p['id']} {len(p['text'])} -> {len(full)}")
        else:
            t.uncompleted_longform += 1

    t.posts.sort(key=lambda p: id_cmp_key(p["id"]))
    t.replies.sort(key=lambda p: id_cmp_key(p["id"]))

    # Feature 3: follow quotes until no new quote appears.
    post_ids = {p["id"] for p in t.posts}
    info = {}
    for p in t.posts:
        for q in p["quotes"]:
            info[q["id"]] = {"q": q, "quote_of": p["id"]}
    order = list(info.keys())
    done = set()
    i = 0
    while i < len(order):
        qid = order[i]
        i += 1
        if qid in done:
            continue
        done.add(qid)
        j = SYND.fetch(qid)
        if j and "__status" not in j:
            entry = info.get(qid)
            if entry:
                entry["q"]["author"] = (j.get("user") or {}).get("screen_name") or entry["q"]["author"]
                entry["q"]["text"] = j.get("text") or entry["q"]["text"]
                entry["q"]["links"] = links_of(j)
                entry["q"]["media"] = media_of(j)
                entry["q"]["is_article"] = bool(j.get("article"))
                entry["q"]["article_title"] = (j.get("article") or {}).get("title")
                entry["q"]["article_preview"] = (j.get("article") or {}).get("preview_text")
                if isinstance(j.get("favorite_count"), int):
                    entry["q"]["favorite_count"] = j["favorite_count"]
            qt = j.get("quoted_tweet") or {}
            if qt.get("id_str"):
                nid = str(qt["id_str"])
                if nid not in info:
                    info[nid] = {
                        "q": {
                            "id": nid,
                            "author": (qt.get("user") or {}).get("screen_name") or "?",
                            "favorite_count": qt.get("favorite_count")
                            if isinstance(qt.get("favorite_count"), int)
                            else None,
                            "text": qt.get("text") or "",
                            "is_article": bool(qt.get("article")),
                            "article_title": (qt.get("article") or {}).get("title"),
                            "article_preview": (qt.get("article") or {}).get("preview_text"),
                            "links": links_of(qt),
                            "media": media_of(qt),
                        },
                        "quote_of": qid,
                    }
                    order.append(nid)
    dlog(f"quoted walk: {len(info)} unique, {len(done)} refetched")
    for qid in order:
        if qid in post_ids or any(c["id"] == qid for c in t.quoted):
            continue
        entry = info.get(qid)
        if entry:
            t.quoted.append({**entry["q"], "quote_of": entry["quote_of"]})

    dlog(f"build total: ms={int((time.time() - t0) * 1000)}")
    return t


def _collect_quotes(t: Thread) -> None:
    post_ids = {p["id"] for p in t.posts + t.ancestors + t.replies}
    seen = set()

    def walk(quotes, quote_of):
        for q in quotes or []:
            nested = q.pop("nested_quotes", []) if isinstance(q, dict) else []
            if q["id"] not in seen and q["id"] not in post_ids:
                seen.add(q["id"])
                t.quoted.append({**q, "quote_of": quote_of})
            walk(nested, q["id"])

    for p in t.posts + t.ancestors + t.replies:
        walk(p.get("quotes"), p["id"])


def build_fx(start_id: str) -> Thread:
    t = Thread(start_id)
    t.route = "fx"
    data, category, status = fx_fetch(f"/2/thread/{start_id}")
    if category is not None:
        raise FetchFailure(category, "fx", status)
    thread = data.get("thread") or []
    status_obj = data.get("status") or {}
    posts, seen = [], set()
    for s in thread:
        if isinstance(s, dict) and str(s.get("id") or "").isdigit() \
                and str(s["id"]) not in seen:
            seen.add(str(s["id"]))
            posts.append(fx_to_tweet(s))
    if status_obj and str(status_obj.get("id") or "") not in seen:
        posts.append(fx_to_tweet(status_obj))
        seen.add(str(status_obj.get("id")))
    if not posts:
        raise FetchFailure("route", "fx", "empty")
    posts.sort(key=lambda p: id_cmp_key(p["id"]))
    start_post = next((p for p in posts if p["id"] == start_id), posts[-1])
    root_author = start_post["author"]
    first_own = next((p for p in posts if p["author"] == root_author), posts[0])
    t.ancestors = [p for p in posts if p["author"] != root_author
                   and id_cmp_key(p["id"]) < id_cmp_key(first_own["id"])]
    t.posts = [p for p in posts if p["author"] == root_author]
    if not t.posts:
        t.posts, t.ancestors = posts, []
    known = {p["id"] for p in t.posts + t.ancestors}
    # Replies by others (author replies to readers stay in replies).
    conv, conv_category, _cs = fx_fetch(
        f"/2/conversation/{start_id}?ranking_mode=recency")
    if conv_category is not None:
        t.route_notes.append(
            "replies could not be fetched via the FxEmbed mirror, so the "
            "reply list may be missing; the thread body is complete as "
            "far as the mirror returned it.")
    else:
        for s in (conv.get("replies") or [])[:100]:
            if not isinstance(s, dict) or not str(s.get("id") or "").isdigit():
                continue
            if str(s["id"]) in known:
                continue
            known.add(str(s["id"]))
            t.replies.append(fx_to_tweet(s))
        t.replies.sort(key=lambda p: id_cmp_key(p["id"]))
    for p in t.posts:
        if p["is_article"] and not p["full_text"]:
            t.uncompleted_longform += 1
    t.route_notes.append(
        "fetched via the FxEmbed mirror (api.fxtwitter.com), an unofficial "
        "third-party route; the post ID and this machine's IP address were "
        "sent to the mirror operator.")
    _collect_quotes(t)
    return t


def build_vx(start_id: str) -> Thread:
    t = Thread(start_id)
    t.route = "vx"
    chain, seen, cur = [], set(), start_id
    while cur and cur not in seen and len(chain) < 500:
        seen.add(cur)
        data, category, status = vx_fetch(cur)
        if category is not None:
            if cur == start_id:
                raise FetchFailure(category, "vx", status)
            t.route_notes.append(
                "a parent post could not be fetched via VxTwitter, so the "
                "start path may be incomplete.")
            break
        post = vx_to_tweet(data)
        chain.append(post)
        cur = post["parent"]
    if not chain:
        raise FetchFailure("route", "vx", "empty")
    chain.sort(key=lambda p: id_cmp_key(p["id"]))
    start_post = next((p for p in chain if p["id"] == start_id), chain[-1])
    root_author = start_post["author"]
    first_own = next((p for p in chain if p["author"] == root_author), chain[0])
    t.ancestors = [p for p in chain if p["author"] != root_author
                   and id_cmp_key(p["id"]) < id_cmp_key(first_own["id"])]
    t.posts = [p for p in chain if p["author"] == root_author] or chain
    if t.posts is chain:
        t.ancestors = []
    for p in t.posts:
        if p["is_article"] and not p["full_text"]:
            t.uncompleted_longform += 1
    t.route_notes.append(
        "fetched via the VxTwitter mirror (api.vxtwitter.com), an "
        "unofficial third-party route; the post ID and this machine's IP "
        "address were sent to the mirror operator. This route is "
        "degraded: no thread down-walk or reply list, and counts may be "
        "stale from cache.")
    _collect_quotes(t)
    return t


def fetch_single(route: str, start_id: str) -> dict:
    """Single-post fetch for --mode post on the selected route."""
    if route == "fx":
        data, category, status = fx_fetch(f"/2/status/{start_id}")
        if category is not None:
            raise FetchFailure(category, "fx", status)
        s = data.get("status") or {}
        if not str(s.get("id") or "").isdigit():
            raise FetchFailure("route", "fx", "unexpected")
        return fx_to_tweet(s)
    if route == "vx":
        data, category, status = vx_fetch(start_id)
        if category is not None:
            raise FetchFailure(category, "vx", status)
        return vx_to_tweet(data)
    j = SYND.fetch(start_id)
    if not j or "__status" in j:
        raise FetchFailure((j or {}).get("reason_category") or "post",
                           "syndication", (j or {}).get("__status"))
    return to_tweet(j)


def build(start_id: str) -> Thread:
    if ROUTE == "fx":
        return build_fx(start_id)
    if ROUTE == "vx":
        return build_vx(start_id)
    t = build_syndication(start_id)
    t.route = "syndication"
    return t

# --- temporary media clipping (opt-in, --media) -----------------------------
# Photos and video contact sheets live only in a private /tmp session.
# The caller reads them, writes a text record, then runs --cleanup.
# Downloaded MP4s and individual frames are deleted inside this process.

def _media_session() -> str:
    global MEDIA_SESSION_DIR
    if MEDIA_SESSION_DIR is None:
        MEDIA_SESSION_DIR = tempfile.mkdtemp(prefix="threadclipperx-")
        os.chmod(MEDIA_SESSION_DIR, 0o700)
        with open(os.path.join(MEDIA_SESSION_DIR, ".threadclipperx-session"), "w", encoding="utf-8") as fh:
            fh.write(f"pid={os.getpid()} created={int(time.time())}\n")
    return MEDIA_SESSION_DIR


def cleanup_session(path: str) -> bool:
    """Delete one ThreadClipperX temp session and verify it is gone."""
    if not path:
        raise ValueError("not a ThreadClipperX temporary session")
    path = path.rstrip(os.sep)
    if not path or os.path.islink(path):
        raise ValueError("not a ThreadClipperX temporary session")
    real = os.path.realpath(path)
    parent = os.path.realpath(tempfile.gettempdir())
    if os.path.dirname(real) != parent or not os.path.basename(real).startswith("threadclipperx-"):
        raise ValueError("not a ThreadClipperX temporary session")
    if not os.path.exists(real):
        raise ValueError("temporary session does not exist (already cleaned up?)")
    marker = os.path.join(real, ".threadclipperx-session")
    if os.path.islink(marker) or not os.path.isfile(marker):
        raise ValueError("not a marked ThreadClipperX temporary session")
    if hasattr(os, "getuid") and os.lstat(real).st_uid != os.getuid():
        raise ValueError("not a ThreadClipperX temporary session")
    try:
        shutil.rmtree(real)
    except OSError as e:
        raise ValueError(f"could not delete temporary session: {e}") from e
    return not os.path.exists(real)


def gc_old_sessions(max_age_seconds: int = 3600) -> int:
    """Remove marked, own, stale sessions; never follow symlinks."""
    removed = 0
    parent = tempfile.gettempdir()
    now = time.time()
    try:
        names = os.listdir(parent)
    except OSError:
        return 0
    for name in names:
        if not name.startswith("threadclipperx-"):
            continue
        path = os.path.join(parent, name)
        try:
            st = os.lstat(path)
            if os.path.islink(path) or not os.path.isdir(path):
                continue
            if hasattr(os, "getuid") and st.st_uid != os.getuid():
                continue
            if now - st.st_mtime < max_age_seconds:
                continue
            if not os.path.isfile(os.path.join(path, ".threadclipperx-session")):
                continue
            shutil.rmtree(path)
            if not os.path.exists(path):
                removed += 1
        except OSError:
            continue
    return removed


def _fav_suffix(p: dict) -> str:
    n = p.get("favorite_count")
    return f" · fav {n}" if isinstance(n, int) else ""


CAPTION_MAX_BYTES = 2 * 1024 * 1024
CAPTION_MAX_CUES = 400


def _video_get_text(url: str, max_bytes: int):
    u = urlparse(url)
    if u.scheme != "https" or u.hostname != "video.twimg.com":
        raise ValueError("unexpected caption host")
    req = (u.path or "/") + (("?" + u.query) if u.query else "")
    status, _h, body = VIDEO_CLIENT.get(
        req, headers={"user-agent": USER_AGENT, "accept": "*/*"}, max_bytes=max_bytes)
    if status != 200:
        raise ValueError("caption fetch failed")
    return body.decode("utf-8", "replace")


def _parse_hls_attrs(line: str) -> dict:
    attrs = {}
    for m in re.finditer(r'([A-Z0-9-]+)=("[^"]*"|[^,]*)', line):
        attrs[m.group(1)] = m.group(2).strip('"')
    return attrs


def _choose_caption_track(master: str, base_url: str):
    tracks = []
    for line in master.splitlines():
        if line.startswith("#EXT-X-MEDIA:") and "TYPE=SUBTITLES" in line:
            a = _parse_hls_attrs(line)
            uri = a.get("URI")
            if not uri:
                continue
            url = urljoin(base_url, uri)
            if urlparse(url).scheme != "https" or urlparse(url).hostname != "video.twimg.com":
                continue
            lang = (a.get("LANGUAGE") or "").lower()
            auto = "auto-generated" in (a.get("CHARACTERISTICS") or "").lower() or "auto-generated" in (a.get("NAME") or "").lower()
            tracks.append({"language": lang or "und", "name": a.get("NAME") or lang,
                           "auto_generated": auto, "url": url})
    if not tracks:
        return None
    def rank(t):
        lang_rank = {"ja": 0, "en": 1}.get(t["language"].split("-")[0].split("_")[0], 2)
        return (lang_rank, 1 if t["auto_generated"] else 0)
    return sorted(tracks, key=rank)[0]


def _parse_vtt(text: str, limit: int = CAPTION_MAX_CUES) -> list:
    cues = []
    blocks = re.split(r"\n\s*\n", text.replace("\r\n", "\n"))
    for block in blocks:
        lines = [ln.strip() for ln in block.splitlines() if ln.strip()]
        if not lines or lines[0].startswith(("WEBVTT", "NOTE", "STYLE", "REGION")):
            continue
        timing = end = None
        body_lines = []
        for ln in lines:
            m = re.match(r"(?:(\d+):)?(\d{2}):(\d{2})\.(\d{3})\s*-->\s*(?:(\d+):)?(\d{2}):(\d{2})\.(\d{3})", ln)
            if m:
                timing = int(m.group(1) or 0) * 3600 + int(m.group(2)) * 60 + int(m.group(3))
                end = int(m.group(5) or 0) * 3600 + int(m.group(6)) * 60 + int(m.group(7))
            elif timing is not None:
                body_lines.append(re.sub(r"<[^>]+>", "", ln))
        if timing is None or not body_lines:
            continue
        body = htmlmod.unescape(" ".join(body_lines)).strip()
        body = re.sub(r"\s+", " ", body)
        if not body:
            continue
        # Rolling auto-captions repeat a growing prefix; merge only when adjacent in time.
        if cues and timing <= cues[-1].get("end_seconds", cues[-1]["start_seconds"]) + 2 and (
                body.startswith(cues[-1]["text"]) or cues[-1]["text"].startswith(body)):
            if len(body) > len(cues[-1]["text"]):
                cues[-1]["text"] = body
            cues[-1]["end_seconds"] = max(cues[-1].get("end_seconds", end), end)
            continue
        cues.append({"start_seconds": timing, "end_seconds": end, "text": body})
        if len(cues) >= limit:
            break
    return cues


def fetch_captions(m: dict):
    """Return caption dict with status ok/none/error. Text only; nothing saved."""
    hls = m.get("hls_url")
    if not hls:
        return {"status": "none"}
    try:
        master = _video_get_text(hls, 512 * 1024)
        track = _choose_caption_track(master, hls)
        if not track:
            return {"status": "none"}
        playlist = _video_get_text(track["url"], 512 * 1024)
        segment_urls = []
        for line in playlist.splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                url = urljoin(track["url"], line)
                if urlparse(url).scheme == "https" and urlparse(url).hostname == "video.twimg.com":
                    segment_urls.append(url)
        if not segment_urls:
            return {"status": "error"}
        cues, total, cue_capped = [], 0, False
        for url in segment_urls[:20]:
            try:
                text = _video_get_text(url, CAPTION_MAX_BYTES)
            except ResponseTooLarge:
                if cues:
                    cue_capped = True
                    break
                raise
            if not text.lstrip("\ufeff \t\r\n").startswith("WEBVTT"):
                raise ValueError("caption segment is not WebVTT")
            total += len(text.encode("utf-8", "ignore"))
            if total > CAPTION_MAX_BYTES:
                cue_capped = True
                break
            cues.extend(_parse_vtt(text, limit=CAPTION_MAX_CUES + 1 - len(cues)))
            if len(cues) > CAPTION_MAX_CUES:
                cues = cues[:CAPTION_MAX_CUES]
                cue_capped = True
                break
        if not cues:
            return {"status": "none"}
        for cue in cues:
            cue.pop("end_seconds", None)
        return {"status": "ok", "language": track["language"], "name": track["name"],
                "auto_generated": track["auto_generated"], "cues": cues,
                "truncated": len(segment_urls) > 20 or cue_capped}
    except Exception:
        return {"status": "error"}



def _media_line(f: dict) -> str:
    if f.get("type") == "captions":
        cap = f.get("captions") or {}
        reason = f.get("reason") or "video contact sheet unavailable"
        if cap.get("status") != "ok":
            return f"[media] {reason}; captions: " + ("fetch failed" if cap.get("status") == "error" else "no caption track found")
        label = (cap.get("name") or cap.get("language") or "").replace(" (auto-generated)", "")
        lines = [f"[media] {reason}; captions below",
                 f"[captions] {label}" + (" (X auto-generated; may contain errors)" if cap.get("auto_generated") else " (X caption track)")]
        for cue in cap.get("cues") or []:
            sec = cue["start_seconds"]
            lines.append(f"{sec//60:02d}:{sec%60:02d} {cue['text']}")
        if cap.get("truncated"):
            lines.append("[captions truncated at the safety cap]")
        return "\n".join(lines)
    if f.get("type") == "photo":
        dims = f"{f['width']}x{f['height']}" if f.get("width") and f.get("height") else ""
        return f"[media] photo {dims} -> {f['path']} (temporary; discard after textification)".replace("  ", " ")
    times = ",".join(f"{t:.1f}s" for t in f.get("frame_times") or [])
    line = (
        f"[media] {f.get('type','video')} {f.get('duration_seconds')}s "
        f"{f.get('width')}x{f.get('height')} -> contact sheet" + (f" ({f['sheet_index']}/{f['sheet_count']})" if f.get("sheet_count",1)>1 else "") + f" {f['path']} "
        f"(frames: {times}; audio: {f.get('audio_status')}; "
        "MP4 already discarded; discard sheet after textification)"
    )
    cap = f.get("captions")
    if cap and cap.get("status") == "ok":
        label = (cap.get("name") or cap.get("language") or "").replace(" (auto-generated)", "")
        lines = [line, f"[captions] {label}" + (" (X auto-generated; may contain errors)" if cap.get("auto_generated") else " (X caption track)")]
        for cue in cap.get("cues") or []:
            sec = cue["start_seconds"]
            lines.append(f"{sec//60:02d}:{sec%60:02d} {cue['text']}")
        if cap.get("truncated"):
            lines.append("[captions truncated at the safety cap]")
        return "\n".join(lines)
    tr = f.get("transcript")
    if tr and tr.get("status") == "ok":
        out = line + "\n[transcript] local ASR command (may contain errors)\n" + tr.get("text", "")
        if tr.get("truncated"):
            out += "\n[transcript truncated at the safety cap]"
        return out
    if tr and tr.get("status") == "error":
        return line + "\n[transcript] local ASR command failed; audio untranscribed"
    if tr and tr.get("status") == "none":
        return line + "\n[transcript] no speech detected by local ASR command"
    return line


def _choose_variant(m: dict, duration: float):
    variants = sorted(m.get("variants") or [], key=lambda v: (max(v.get("width") or 0, v.get("height") or 0), v.get("bitrate") or 0))
    usable = []
    for v in variants:
        est = (v.get("bitrate") or 0) * duration / 8
        if est and est > VIDEO_MAX_BYTES:
            continue
        usable.append(v)
    if not usable:
        return None
    target = {1: 1024, 2: 1280, 3: 1920}.get(MEDIA_ACCURACY, 1024)
    for v in usable:
        if max(v.get("width") or 0, v.get("height") or 0) >= target:
            return v
    return usable[-1]


def _contact_sheet(frame_paths, times, out_path, tile_width):
    from PIL import Image, ImageDraw
    images = []
    for path in frame_paths:
        im = Image.open(path).convert("RGB")
        if im.width != tile_width:
            im = im.resize((tile_width, max(1, round(im.height * tile_width / im.width))))
        images.append(im)
    label_h = 24
    cell_h = max(im.height for im in images) + label_h
    cols = min(range(1, len(images) + 1), key=lambda c: (
        max(c * tile_width, math.ceil(len(images) / c) * cell_h),
        c * math.ceil(len(images) / c) - len(images)))
    rows = math.ceil(len(images) / cols)
    sheet = Image.new("RGB", (cols * tile_width, rows * cell_h), "white")
    draw = ImageDraw.Draw(sheet)
    for i, (im, t) in enumerate(zip(images, times)):
        x = (i % cols) * tile_width
        y = (i // cols) * cell_h
        sheet.paste(im, (x, y + label_h))
        draw.text((x + 6, y + 5), f"{t:.1f}s", fill="black")
    sheet.save(out_path, "JPEG", quality=82)


def _run_asr(mp4: str, session: str):
    """Run the user-supplied local ASR command on extracted audio.

    The command is chosen by the operator via --asr-command, never from
    post content. It receives the WAV path as its last argument, or in
    place of a literal {audio} token, and prints the transcript to
    stdout. No model is bundled; audio and any sidecar files the
    command writes beside it are deleted afterwards.
    Status "none" means no audio stream or no speech detected, which
    is distinct from "error" (the command itself failed).
    """
    try:
        argv = shlex.split(ASR_COMMAND or "")
    except ValueError:
        return {"status": "error"}
    if not argv:
        return {"status": "error"}
    asr_dir = os.path.join(session, f".asr-{secrets.token_hex(4)}")
    wav = os.path.join(asr_dir, "audio.wav")
    try:
        os.makedirs(asr_dir, exist_ok=True)
        ff = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", mp4,
                             "-vn", "-ac", "1", "-ar", "16000", wav],
                            timeout=60, stdout=subprocess.DEVNULL,
                            stderr=subprocess.PIPE, text=True,
                            encoding="utf-8", errors="replace")
        if ff.returncode != 0:
            err = (ff.stderr or "").lower()
            if ("does not contain any stream" in err
                    or "matches no streams" in err
                    or "output file #0 does not contain" in err):
                return {"status": "none"}
            return {"status": "error"}
        if any("{audio}" in a for a in argv):
            argv = [a.replace("{audio}", wav) for a in argv]
        else:
            argv = argv + [wav]
        out = subprocess.run(argv, timeout=300, stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             text=True, encoding="utf-8", errors="replace")
        if out.returncode != 0:
            return {"status": "error"}
        raw = (out.stdout or "").strip()
        if not raw:
            return {"status": "none"}
        return {"status": "ok", "text": raw[:200000],
                "truncated": len(raw) > 200000}
    except Exception:
        return {"status": "error"}
    finally:
        shutil.rmtree(asr_dir, ignore_errors=True)


def _clip_video(post_id: str, index: int, m: dict, captions=None):
    if captions is None:
        captions = fetch_captions(m) if m.get("type") == "video" else {"status": "none"}
    duration = (m.get("duration_millis") or 0) / 1000
    if duration > VIDEO_MAX_SECONDS or (duration <= 0 and m.get("type") != "gif"):
        raise ValueError("video duration outside supported range")
    variant = _choose_variant(m, duration or 10)
    if not variant:
        raise ValueError("no MP4 variant within size cap")
    u = urlparse(variant["url"])
    req = (u.path or "/") + (("?" + u.query) if u.query else "")
    status, _h, body = VIDEO_CLIENT.get(
        req, headers={"user-agent": USER_AGENT, "accept": "video/mp4,*/*"}, max_bytes=VIDEO_MAX_BYTES)
    if status != 200 or not body or len(body) > VIDEO_MAX_BYTES:
        raise ValueError("video download failed or oversize")
    if len(body) < 12 or body[4:8] != b"ftyp":
        raise ValueError("downloaded file is not MP4")
    session = _media_session()
    token = secrets.token_hex(4)
    mp4 = os.path.join(session, f".{post_id}-{index}-{token}.mp4")
    frames_dir = os.path.join(session, f".frames-{post_id}-{index}-{token}")
    os.makedirs(frames_dir, exist_ok=True)
    try:
        with open(mp4, "wb") as fh:
            fh.write(body)
        if duration <= 0:
            probe = subprocess.run(["ffmpeg", "-nostdin", "-i", mp4], timeout=15,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace")
            dm = re.search(r"Duration: (\d+):(\d+):(\d+(?:\.\d+)?)", probe.stderr or "")
            if not dm:
                raise ValueError("GIF duration could not be measured")
            duration = int(dm.group(1)) * 3600 + int(dm.group(2)) * 60 + float(dm.group(3))
            if duration <= 0 or duration > VIDEO_MAX_SECONDS:
                raise ValueError("video duration outside supported range")
        transcript = None
        if ASR_COMMAND and m.get("type") == "video" and captions.get("status") != "ok":
            transcript = _run_asr(mp4, session)
        # フレーム抽出の制限時間は ASR の後に数える (ASR が長くても
        # 文字起こしとシートを道連れにしない)
        deadline = time.monotonic() + 45
        max_frames = {1: 12, 2: 20, 3: 30}.get(MEDIA_ACCURACY, 12)
        tile_width = {1: 512, 2: 640, 3: 768}.get(MEDIA_ACCURACY, 512)
        step = {1: 5.0, 2: 2.0, 3: 1.0}.get(MEDIA_ACCURACY, 5.0)
        count = max(1, min(max_frames, max(6 if duration >= 1 else 1, math.ceil(duration / step))))
        times = [duration * (i + 0.5) / count for i in range(count)]
        frame_paths = []
        for i, t in enumerate(times):
            fp = os.path.join(frames_dir, f"{i:02d}.jpg")
            cmd = ["ffmpeg", "-nostdin", "-v", "error", "-ss", f"{t:.3f}",
                   "-i", mp4, "-frames:v", "1", "-vf", f"scale={tile_width}:-2",
                   "-q:v", "3", fp]
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("ffmpeg total time limit exceeded")
            subprocess.run(cmd, check=True, timeout=remaining,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if os.path.isfile(fp) and os.path.getsize(fp) > 0:
                frame_paths.append(fp)
            else:
                times[i] = None
        times = [t for t in times if t is not None]
        if not frame_paths:
            fp = os.path.join(frames_dir, "00.jpg")
            subprocess.run(["ffmpeg","-nostdin","-v","error","-ss","0","-i",mp4,"-frames:v","1","-vf",f"scale={tile_width}:-2","-q:v","3",fp],check=True,timeout=max(1,deadline-time.monotonic()),stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
            if os.path.isfile(fp) and os.path.getsize(fp)>0:
                frame_paths=[fp];times=[0.0]
        if not frame_paths:
            raise ValueError("no frames could be extracted")
        sheets = []
        chunks = [(frame_paths[i:i+12], times[i:i+12]) for i in range(0, len(frame_paths), 12)]
        for si, (chunk_paths, chunk_times) in enumerate(chunks, 1):
            suffix = f"-{si}" if len(chunks) > 1 else ""
            sheet = os.path.join(session, f"{post_id}-{index}-contact-sheet{suffix}.jpg")
            _contact_sheet(chunk_paths, chunk_times, sheet, tile_width)
            sheets.append({
                "type": m["type"], "width": variant.get("width") or m.get("width"),
                "height": variant.get("height") or m.get("height"),
                "duration_seconds": round(duration, 1),
                "path": sheet, "frame_times": [round(t, 1) for t in chunk_times],
                "sheet_index": si, "sheet_count": len(chunks),
                "audio_status": ("X caption track below" if captions.get("status") == "ok" and si == 1 else "X caption track on sheet 1" if captions.get("status") == "ok" else "local ASR transcript below" if transcript and transcript.get("status") == "ok" and si == 1 else "local ASR transcript on sheet 1" if transcript and transcript.get("status") == "ok" else "no speech detected by local ASR command" if transcript and transcript.get("status") == "none" else "untranscribed (local ASR command failed; burned-in subtitles may be read from frames)" if transcript and transcript.get("status") == "error" else "untranscribed (caption fetch failed; burned-in subtitles may be read from frames)" if captions.get("status") == "error" else "untranscribed (no caption track found; burned-in subtitles may be read from frames)"),
                "captions": captions if si == 1 else None,
                "transcript": transcript if si == 1 else None,
                "accuracy": MEDIA_ACCURACY, "temporary": True,
            })
        return sheets
    finally:
        try:
            os.remove(mp4)
        except OSError:
            pass
        shutil.rmtree(frames_dir, ignore_errors=True)


def fetch_media(posts) -> list:
    """Clip photos/videos into one private temporary session.

    Sets p["media_files"]. The MP4 and individual frames never survive
    this function; photos/contact sheets survive only until --cleanup.
    """
    global MEDIA_SESSION_DIR
    notes, failed, count, videos, capped, saved = [], 0, 0, 0, False, 0
    has_video = any(m.get("type") != "photo" for p in posts for m in (p.get("media") or []))
    video_ready = True
    if has_video:
        missing = []
        if not shutil.which("ffmpeg"):
            missing.append("ffmpeg")
        try:
            import PIL  # noqa: F401
        except Exception:
            missing.append("Pillow")
        video_ready = not missing
        if missing:
            notes.append("video clipping skipped: missing " + " and ".join(missing) + " (required for video contact sheets)")
    for p in posts:
        files = []
        for i, m in enumerate(p.get("media") or []):
            count += 1
            if count > MEDIA_MAX_FILES:
                capped = True
                break
            try:
                if m["type"] == "photo":
                    u = urlparse(m["url"])
                    if u.hostname != "pbs.twimg.com":
                        raise ValueError("unexpected photo host")
                    variant_name = {1: "small", 2: "medium", 3: "large"}.get(MEDIA_ACCURACY, "small")
                    long_edge = max(m.get("width") or 0, m.get("height") or 0)
                    if long_edge and long_edge <= 680:
                        variant_name = "small"
                    elif long_edge and long_edge <= 1200 and variant_name == "large":
                        variant_name = "medium"
                    try:
                        status, _h, body = MEDIA_CLIENT.get(
                            u.path + f"?name={variant_name}",
                            headers={"user-agent": USER_AGENT, "accept": "image/*,*/*"}, max_bytes=MEDIA_MAX_BYTES)
                    except ResponseTooLarge:
                        if variant_name == "small": raise
                        status, body = 0, b""
                    if status != 200 and variant_name != "small":
                        status, _h, body = MEDIA_CLIENT.get(
                            u.path + "?name=small",
                            headers={"user-agent": USER_AGENT, "accept": "image/*,*/*"}, max_bytes=MEDIA_MAX_BYTES)
                    if status != 200 or not body or len(body) > MEDIA_MAX_BYTES:
                        raise ValueError("photo download failed or oversize")
                    ext = os.path.splitext(u.path)[1].lower()
                    if ext not in (".jpg", ".jpeg", ".png", ".webp"):
                        ext = ".jpg"
                    path = os.path.join(_media_session(), f"{p['id']}-{i+1}-photo{ext}")
                    with open(path, "wb") as fh:
                        fh.write(body)
                    files.append({"type": "photo", "width": m.get("width"),
                                  "height": m.get("height"), "path": path,
                                  "temporary": True})
                else:
                    captions = fetch_captions(m) if m.get("type") == "video" else {"status": "none"}
                    if not video_ready:
                        if m.get("type") == "video":
                            files.append({"type": "captions", "captions": captions, "temporary": False, "reason": "video contact sheet skipped (missing dependency)"})
                        continue
                    if videos >= MEDIA_MAX_VIDEOS:
                        capped = True
                        if m.get("type") == "video" and captions.get("status") == "ok":
                            files.append({"type": "captions", "captions": captions, "temporary": False, "reason": "video contact sheet skipped (run cap)"})
                        continue
                    try:
                        files.extend(_clip_video(p["id"], i + 1, m, captions))
                    except Exception:
                        if m.get("type") == "video":
                            files.append({"type": "captions", "captions": captions, "temporary": False, "reason": "video contact sheet failed"})
                        raise
                    videos += 1
                saved += 1
            except Exception as e:
                failed += 1
                notes.append(f"media clip failed for post {p['id']}: {e}")
        if files:
            p["media_files"] = files
    if capped:
        notes.append("media clipping stopped at the run cap; later contact sheets/photos were not fetched (caption text may still be included).")
    if saved == 0 and MEDIA_SESSION_DIR:
        shutil.rmtree(MEDIA_SESSION_DIR, ignore_errors=True)
        if not os.path.exists(MEDIA_SESSION_DIR):
            MEDIA_SESSION_DIR = None
    if MEDIA_SESSION_DIR:
        notes.append(
            f"temporary media session: {MEDIA_SESSION_DIR} — read it, write the "
            f"text record, then run: threadclipperx.py --cleanup {MEDIA_SESSION_DIR}")
    return notes


# --- rendering ---------------------------------------------------------------


def post_text(p: dict) -> str:
    if p.get("full_text"):
        return expand_links(p["full_text"], p["links"])
    if p.get("is_article") and (p.get("article_title") or p.get("article_preview")):
        parts = [x for x in (p.get("article_title"), p.get("article_preview")) if x]
        return expand_links("\n\n".join(parts), p["links"])
    return expand_links(p["text"], p["links"])


def render(t: Thread) -> str:
    head = (
        f"[x-thread] @{t.posts[0]['author']} / {len(t.posts)} posts / "
        f"root={t.posts[0]['id']} / start={t.start_id}"
    )
    lines = [head]
    for i, p in enumerate(t.posts):
        lines += ["", f"{i + 1}. {p['id']} · {p.get('created_at') or '?'}{_fav_suffix(p)}", post_text(p)]
        for f in p.get("media_files") or []:
            lines.append(_media_line(f))
    if t.quoted:
        lines += ["", f"[x-thread] quoted by the thread ({len(t.quoted)}):"]
        for q in t.quoted:
            lines.append(f"- {q['id']} · @{q['author']} · quoted by {q['quote_of']}{_fav_suffix(q)}")
            lines.append(f"  {post_text(q).replace(chr(10), ' ')}")
            for f in q.get("media_files") or []:
                lines.append("  " + _media_line(f).replace("\n", "\n  "))
    if t.ancestors:
        lines += [
            "",
            f"[x-thread] start path between the start post and the root, "
            f"by other authors ({len(t.ancestors)}):",
        ]
        for p in t.ancestors:
            lines.append(f"- {p['id']} · @{p['author']} · {p.get('created_at') or '?'}{_fav_suffix(p)} → {p['parent'] or '-'}")
            lines.append(f"  {post_text(p).replace(chr(10), ' ')}")
            for f in p.get("media_files") or []:
                lines.append("  " + _media_line(f).replace("\n", "\n  "))
    if t.replies:
        lines += ["", f"[x-thread] replies by others ({len(t.replies)}):"]
        for p in t.replies:
            lines.append(f"- {p['id']} · @{p['author']} · {p.get('created_at') or '?'} → {p['parent']}")
            lines.append(f"  {post_text(p).replace(chr(10), ' ')}")
    notes = []
    notes += getattr(t, "route_notes", [])
    notes += ROUTE_NOTES
    if UPDATE_NOTICE:
        notes.append(UPDATE_NOTICE)
    if not t.start_page_ok:
        notes.append(
            "the start post's page could not be fetched, so the continuation, "
            "the replies and long-form completion may be missing. The posts "
            "above come from syndication and are complete as far as they go."
        )
    if t.uncompleted_longform:
        notes.append(
            f"{t.uncompleted_longform} long-form post(s) could not be completed, "
            "so their text may be truncated."
        )
    if t.replies:
        notes.append(
            "the reply list shows only what the route exposes without a "
            "login, so its count is a floor, not a total."
        )
    notes += t.media_notes
    if notes:
        lines += ["", "[x-thread] notes:"]
        lines += [f"- {n}" for n in notes]
    return "\n".join(lines)


def to_json(t: Thread) -> dict:
    def shape(p, full=False, fav=True):
        d = {
            "id": p["id"],
            "author": p["author"],
            "created_at": p.get("created_at"),
            "text": post_text(p),
            "is_note": p["is_note"],
            "is_article": p.get("is_article", False),
            "article_title": p.get("article_title"),
            "note_completed": bool(p.get("full_text")),
            "parent": p["parent"],
            "url": f"https://x.com/{p['author']}/status/{p['id']}",
        }
        if fav and isinstance(p.get("favorite_count"), int):
            d["favorite_count"] = p["favorite_count"]
        if p.get("media_files"):
            d["media"] = p["media_files"]
        return d

    def _shape_quoted(q):
        d = {
            "id": q["id"],
            "author": q["author"],
            "text": post_text(q),
            "quote_of": q["quote_of"],
            "url": f"https://x.com/{q['author']}/status/{q['id']}",
        }
        if isinstance(q.get("favorite_count"), int):
            d["favorite_count"] = q["favorite_count"]
        if q.get("media_files"):
            d["media"] = q["media_files"]
        return d

    chain_ok = all(
        i == 0 or any(q["id"] == p["parent"] for q in t.posts)
        for i, p in enumerate(t.posts)
    )
    return {
        "start_id": t.start_id,
        "root_id": t.posts[0]["id"] if t.posts else None,
        "author": t.posts[0]["author"] if t.posts else None,
        "posts": [shape(p) for p in t.posts],
        "ancestors": [shape(p) for p in t.ancestors],
        "replies": [shape(p, fav=False) for p in t.replies],
        "quoted": [_shape_quoted(q) for q in t.quoted],
        "excluded": t.excluded,
        "diagnostics": {
            "chain_ok": chain_ok,
            "start_included": any(
                p["id"] == t.start_id for p in t.posts + t.ancestors + t.replies
            ),
            "notes_completed": sum(1 for p in t.posts + t.ancestors if p.get("full_text")),
            "media_notes": t.media_notes,
            "tco_remaining": len(re.findall(r"https://t\.co/\w+", render(t))),
            "start_page_ok": t.start_page_ok,
            "uncompleted_longform": t.uncompleted_longform,
            "media_session": MEDIA_SESSION_DIR,
            "media_cleanup_required": bool(MEDIA_SESSION_DIR),
            "route": getattr(t, "route", None),
            "route_notes": getattr(t, "route_notes", []) + ROUTE_NOTES,
            "update_notice": UPDATE_NOTICE,
        },
    }


def main(argv=None) -> int:
    global MEDIA_ENABLED, MEDIA_ACCURACY, MEDIA_SESSION_DIR, ASR_COMMAND
    global ROUTE, ALLOW_ROUTE_FALLBACK, ROUTE_USED, ROUTE_NOTES, UPDATE_NOTICE
    MEDIA_ENABLED = False
    MEDIA_ACCURACY = 1
    MEDIA_SESSION_DIR = None
    ASR_COMMAND = None
    ROUTE = "fx"
    ALLOW_ROUTE_FALLBACK = False
    ROUTE_USED = None
    ROUTE_NOTES = []
    UPDATE_NOTICE = None
    old_handlers = {}
    def _terminate(signum, _frame):
        raise SystemExit(128 + signum)
    try:
        for sig in (signal.SIGTERM, signal.SIGINT):
            old_handlers[sig] = signal.signal(sig, _terminate)
    except (ValueError, OSError):
        old_handlers = {}
    completed = False
    try:
        result = _main_impl(argv)
        completed = True
        return result
    finally:
        for sig, handler in old_handlers.items():
            try: signal.signal(sig, handler)
            except (ValueError, OSError): pass
        if not completed and MEDIA_SESSION_DIR:
            shutil.rmtree(MEDIA_SESSION_DIR, ignore_errors=True)


def _main_impl(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Fetch an X post/thread without a browser.")
    ap.add_argument("target", nargs="?", help="status URL (x/twitter/fxtwitter/vxtwitter/oembed) or bare post ID")
    ap.add_argument("--json", action="store_true", help="emit structured JSON instead of the text digest")
    ap.add_argument(
        "--mode",
        choices=["thread", "post"],
        default="thread",
        help="thread builds the whole author thread (default). post reads only the one post on the selected route.",
    )
    ap.add_argument(
        "--media",
        action="store_true",
        help="clip photos and videos into a private temporary session; videos become timestamped contact sheets and MP4s are discarded immediately.",
    )
    ap.add_argument("--media-accuracy", type=int, choices=[1, 2, 3], default=1,
                    help="1=standard, 2=denser/larger, 3=maximum frame density/resolution")
    ap.add_argument("--asr-command", metavar="CMD", default=None,
                    help="optional local speech-recognition command for videos without a caption track; "
                         "receives a temporary WAV path as its last argument (or via {audio}) and prints the transcript. "
                         "No model is bundled.")
    ap.add_argument("--route", choices=["fx", "vx", "syndication"], default="fx",
                    help="fetch route: fx = FxEmbed mirror (default), vx = VxTwitter mirror "
                         "(degraded), syndication = legacy embed endpoint (manual only, "
                         "currently returns 403). Mirror routes send the post ID and this "
                         "machine's IP address to the mirror operator.")
    ap.add_argument("--allow-route-fallback", action="store_true",
                    help="household standing permission: on a route-side failure of the "
                         "fx route, retry via vx automatically and disclose it. Without "
                         "this flag the tool stops with a route-switch proposal (exit 5).")
    ap.add_argument("--cleanup", metavar="SESSION_DIR",
                    help="delete a ThreadClipperX temporary media session and verify removal")
    ap.add_argument("--version", action="version", version=f"ThreadClipperX {VERSION}")
    args = ap.parse_args(argv)

    global MEDIA_ENABLED, MEDIA_ACCURACY, MEDIA_SESSION_DIR, ASR_COMMAND
    global ROUTE, ALLOW_ROUTE_FALLBACK, ROUTE_USED, ROUTE_NOTES, UPDATE_NOTICE
    MEDIA_ENABLED = False
    MEDIA_ACCURACY = 1
    MEDIA_SESSION_DIR = None
    ASR_COMMAND = args.asr_command
    ROUTE = args.route
    ALLOW_ROUTE_FALLBACK = args.allow_route_fallback
    ROUTE_USED = None
    ROUTE_NOTES = []
    UPDATE_NOTICE = None
    gc_old_sessions()
    if args.cleanup:
        try:
            ok = cleanup_session(args.cleanup)
        except ValueError as e:
            print(f"error: {e}", file=sys.stderr)
            return 2
        print(f"[threadclipperx] temporary media discarded: {args.cleanup} (verified={str(ok).lower()})")
        return 0 if ok else 4
    if not args.target:
        ap.error("target is required unless --cleanup is used")
    if args.media:
        MEDIA_ENABLED = True
        MEDIA_ACCURACY = args.media_accuracy

    target = status_target(args.target)
    if target is None:
        print(f"error: not an X status URL or post ID: {args.target}", file=sys.stderr)
        return 2
    _author_hint, start_id = target

    def attempt(route):
        global ROUTE
        ROUTE = route
        if args.mode == "post":
            return fetch_single(route, start_id)
        return build(start_id)

    def rerun_command():
        parts = ["threadclipperx.py", "--route", "vx"]
        if args.mode != "thread":
            parts += ["--mode", args.mode]
        if args.json:
            parts.append("--json")
        if args.media:
            parts.append("--media")
            if args.media_accuracy != 1:
                parts += ["--media-accuracy", str(args.media_accuracy)]
        if args.asr_command:
            parts += ["--asr-command", shlex.quote(args.asr_command)]
        parts.append(shlex.quote(args.target))
        return " ".join(parts)

    try:
        result = attempt(ROUTE)
        ROUTE_USED = ROUTE
        if ROUTE == "fx":
            note_main_route_success()
    except (FetchFailure, LookupError) as e:
        if isinstance(e, FetchFailure):
            category, failed_route, status = e.category, e.route, e.status
        else:
            category = str(e) if str(e) in ("post", "route") else "post"
            failed_route, status = ROUTE, None
        if failed_route == "fx" and category == "route":
            UPDATE_NOTICE = note_main_route_failure()
            if ALLOW_ROUTE_FALLBACK:
                ROUTE_NOTES.append(
                    "the FxEmbed route failed route-side, so this was "
                    "fetched via the VxTwitter fallback under the "
                    "household's standing --allow-route-fallback permission.")
                try:
                    result = attempt("vx")
                    ROUTE_USED = "vx"
                except (FetchFailure, LookupError) as e2:
                    cat2 = e2.category if isinstance(e2, FetchFailure) else "route"
                    print(f"error: start post {start_id} unavailable via vx "
                          f"fallback reason_category={cat2}", file=sys.stderr)
                    if UPDATE_NOTICE:
                        print(f"[threadclipperx] {UPDATE_NOTICE}", file=sys.stderr)
                    return 4 if cat2 == "route" else 3
            else:
                print(f"error: start post {start_id} unavailable via fx "
                      f"reason_category=route status={status}", file=sys.stderr)
                print("[threadclipperx] route-switch proposal: the FxEmbed "
                      "mirror failed route-side. Consult the owner about "
                      "switching to the VxTwitter mirror (the post ID and "
                      "this machine's IP address would go to that operator; "
                      "the result is degraded: no thread down-walk or reply "
                      "list, counts may be stale). If the owner agrees, "
                      f"re-run: {rerun_command()}", file=sys.stderr)
                if UPDATE_NOTICE:
                    print(f"[threadclipperx] {UPDATE_NOTICE}", file=sys.stderr)
                return 5
        else:
            print(f"error: start post {start_id} unavailable via "
                  f"{failed_route} reason_category={category}", file=sys.stderr)
            return 4 if category == "route" else 3

    if args.mode == "post":
        p = result
        media_notes = []
        if MEDIA_ENABLED:
            media_notes = fetch_media([p])
        route_notes = list(ROUTE_NOTES)
        if ROUTE_USED == "fx":
            route_notes.append(
                "fetched via the FxEmbed mirror (api.fxtwitter.com), an "
                "unofficial third-party route; the post ID and this "
                "machine's IP address were sent to the mirror operator.")
        elif ROUTE_USED == "vx":
            route_notes.append(
                "fetched via the VxTwitter mirror (api.vxtwitter.com), an "
                "unofficial third-party route; the post ID and this "
                "machine's IP address were sent to the mirror operator. "
                "Counts may be stale from cache.")
        if UPDATE_NOTICE:
            route_notes.append(UPDATE_NOTICE)
        if args.json:
            pd = {
                "id": p["id"], "author": p["author"], "created_at": p["created_at"],
                "text": post_text(p), "is_note": p["is_note"],
                "is_article": p["is_article"], "article_title": p["article_title"],
                "parent": p["parent"],
                "url": f"https://x.com/{p['author']}/status/{p['id']}",
            }
            if isinstance(p.get("favorite_count"), int):
                pd["favorite_count"] = p["favorite_count"]
            if p.get("media_files"):
                pd["media"] = p["media_files"]
            print(json.dumps({"posts": [pd], "diagnostics": {"media_session": MEDIA_SESSION_DIR, "media_cleanup_required": bool(MEDIA_SESSION_DIR), "media_notes": media_notes, "route": ROUTE_USED, "route_notes": route_notes, "update_notice": UPDATE_NOTICE}}, ensure_ascii=False, indent=2))
        else:
            print(f"[x-thread] @{p['author']} / 1 post / start={start_id}")
            print(f"\n1. {p['id']} · {p.get('created_at') or '?'}{_fav_suffix(p)}")
            print(post_text(p))
            for f in p.get("media_files") or []:
                print(_media_line(f))
            if (p["is_note"] or p["is_article"]) and not p.get("full_text"):
                print("\n[x-thread] long-form post: text may be truncated in post mode. Use --mode thread for the full text.")
            if media_notes or route_notes:
                print("\n[x-thread] notes:")
                for n in route_notes + media_notes:
                    print(f"- {n}")
        return 0

    t = result

    if MEDIA_ENABLED:
        t.media_notes = fetch_media(list(t.posts) + list(t.ancestors) + list(t.quoted))

    if args.json:
        print(json.dumps(to_json(t), ensure_ascii=False, indent=2))
    else:
        digest = render(t)
        print(digest)
        if os.environ.get("X_THREAD_DEBUG") == "1":
            path = os.environ.get("X_THREAD_RENDER", "/tmp/x-thread-render.txt")
            try:
                with open(path, "a", encoding="utf-8") as fh:
                    fh.write(f"\n########## start={start_id} ##########\n{digest}\n")
            except OSError:
                pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
