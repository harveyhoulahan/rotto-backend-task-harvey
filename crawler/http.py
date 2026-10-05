"""All network access. curl_cffi Chrome impersonation, proxy from env, every attempt classified and logged."""
from __future__ import annotations

import json
import os
import random
import re
import string
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import UTC, datetime

from curl_cffi import CurlInfo, CurlOpt
from curl_cffi import requests as cffi_requests

from .config import Proxy, Settings

PROFILES = [p.strip() for p in os.getenv("IMPERSONATE_PROFILES", "chrome").split(",") if p.strip()]
UK_HEADERS = {
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "en-GB,en;q=0.9",
    "Upgrade-Insecure-Requests": "1",
}

CF_CHALLENGE = re.compile(r"cf-chl|_cf_chl_opt|cf_chl_|/cdn-cgi/challenge-platform/h/", re.I)
TITLE_MARKERS = [
    ("cf_challenge", re.compile(r"Just a moment|Attention Required", re.I)),
    ("access_denied", re.compile(r"Access Denied|Request unsuccessful|Pardon Our Interruption", re.I)),
    ("indeed_verification", re.compile(r"Additional Verification Required|Security Check", re.I)),
    ("login_wall", re.compile(r"^\s*(?:Sign (?:In|Up)\b|Authenticating\.\.\.|LinkedIn Login)", re.I)),
]
WIDGET_MARKERS = [
    ("cf_challenge", CF_CHALLENGE),
    ("captcha", re.compile(r"class=[\"'][^\"']*\b(?:g-recaptcha|h-captcha)\b"
                           r"|captcha-delivery\.com|hcaptcha\.com/1/api", re.I)),
]
INTERSTITIAL_MAX = 60_000
_TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)


@dataclass
class Response:
    url: str
    status: int | None
    text: str
    bytes: int
    latency_ms: int
    outcome: str
    block_reason: str | None = None
    error: str | None = None
    final_url: str | None = None
    headers: dict = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.outcome == "ok"


class Wire:
    """Bytes for the current transfer from libcurl's debug callback: request and response headers, the compressed
    body and TLS handshake records. Conservative: headers are counted decoded, while HTTP/2 sends them compressed,
    so real tunnel bytes measured 77-100% of this. Reset before each request."""
    COUNTED = frozenset({1, 2, 3, 4, 5, 6})

    def __init__(self):
        self.n = 0

    def __call__(self, kind: int, data: bytes) -> None:
        if kind in self.COUNTED:
            self.n += len(data)


def new_session(profile: str) -> cffi_requests.Session:
    return cffi_requests.Session(impersonate=profile, use_thread_local_curl=False,
                                 curl_options={CurlOpt.VERBOSE: 1, CurlOpt.DEBUGFUNCTION: Wire()})


def _wire(session) -> Wire | None:
    w = getattr(session, "curl_options", {}).get(CurlOpt.DEBUGFUNCTION)
    return w if isinstance(w, Wire) else None


class Budget:
    def __init__(self, max_bytes: int, max_seconds: float):
        self.max_bytes, self.max_seconds = max_bytes, max_seconds
        self.bytes = 0
        self.started = time.monotonic()
        self._lock = threading.Lock()

    def add(self, n: int) -> None:
        with self._lock:
            self.bytes += n

    def exhausted(self) -> str | None:
        if self.bytes >= self.max_bytes:
            return "byte budget"
        if time.monotonic() - self.started >= self.max_seconds:
            return "time budget"
        return None


class Breaker:
    """Pauses a board when its exit IPs are being refused wholesale: if at least half of the last `window` attempts
    were blocked, no request is sent for `pause_s`, doubling (to 10 min) while blocks continue. Retrying into a
    flagged pool only adds blocks; measured on Indeed, 93% of fresh IPs were challenged for a few minutes, then 0%."""

    def __init__(self, window: int, threshold: float, pause_s: float, max_pause_s: float = 600.0):
        self.window, self.threshold, self.base, self.max = window, threshold, pause_s, max_pause_s
        self.recent: deque[bool] = deque(maxlen=window)
        self.pause = pause_s
        self.open_until = 0.0
        self._lock = threading.Lock()

    def record(self, blocked: bool) -> float:
        """-> seconds of pause just started (0 if none)."""
        with self._lock:
            self.recent.append(blocked)
            if not blocked and len(self.recent) == self.window and not any(self.recent):
                self.pause = self.base
            if len(self.recent) < self.window or sum(self.recent) < self.threshold * self.window:
                return 0.0
            if time.monotonic() < self.open_until:
                return 0.0
            started = self.pause
            self.open_until = time.monotonic() + started
            self.pause = min(self.pause * 2, self.max)
            self.recent.clear()
            return started

    def wait(self, stop: threading.Event, budget: Budget) -> None:
        while not stop.is_set() and not budget.exhausted() and (left := self.open_until - time.monotonic()) > 0:
            time.sleep(min(5.0, left))


class Fetcher:
    def __init__(self, *, source: str, proxy: Proxy | None, settings: Settings, store, run_id: int,
                 budget: Budget, log_path: str | None = None):
        self.source, self.proxy, self.s, self.store, self.run_id = source, proxy, settings, store, run_id
        self.budget = budget
        self._tl = threading.local()
        self._log_path = log_path
        self.stop = threading.Event()
        per_source = os.getenv(f"IMPERSONATE_PROFILES_{source.upper()}", "")
        self.profiles = [p.strip() for p in per_source.split(",") if p.strip()] or PROFILES
        self.sticky_n = int(os.getenv(f"STICKY_REQUESTS_{source.upper()}", "0"))
        self.breaker = Breaker(int(os.getenv("BREAKER_WINDOW", "30")), float(os.getenv("BREAKER_THRESHOLD", "0.5")),
                               float(os.getenv("BREAKER_PAUSE_S", "90")))

    def _thread_session(self):
        """For sticky_n > 0: one proxy session (same IP, cookies) per worker for up to sticky_n requests."""
        tl = self._tl
        if getattr(tl, "session", None) is None or tl.count >= self.sticky_n:
            if getattr(tl, "session", None) is not None:
                tl.session.close()
            tl.tag = self._new_tag()
            tl.profile = random.choice(self.profiles)
            tl.session = new_session(tl.profile)
            tl.count = 0
        tl.count += 1
        return tl.session, tl.tag, tl.profile

    def _drop_thread_session(self):
        tl = self._tl
        if getattr(tl, "session", None) is not None:
            tl.session.close()
            tl.session = None

    @staticmethod
    def _new_tag() -> str:
        return "".join(random.choices(string.ascii_lowercase + string.digits, k=10))

    def _pace(self) -> None:
        last = getattr(self._tl, "last", 0.0)
        wait = last + self.s.min_interval_s + random.uniform(0, self.s.jitter_s) - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        self._tl.last = time.monotonic()

    @staticmethod
    def classify(status: int | None, text: str, headers: dict, final_url: str | None) -> tuple[str, str | None]:
        if status is None:
            return "error", None
        if status in (404, 410):
            return "not_found", None
        if status in (401, 403, 429, 503, 999):
            if headers.get("cf-mitigated") == "challenge" or CF_CHALLENGE.search(text or "") \
                    or re.search(r"<title>\s*Just a moment", text or "", re.I):
                return "blocked", f"http_{status}_cf_challenge"
            if status == 401 or re.search(r"Authenticating\.\.\.|Sign In \| Indeed", text or ""):
                return "blocked", f"http_{status}_login_wall"
            return "blocked", f"http_{status}"
        if 500 <= status < 600:
            return "error", f"http_{status}"
        if status >= 400:
            return "error", f"http_{status}"
        m = _TITLE.search((text or "")[:20_000])
        title = m.group(1) if m else ""
        for name, rx in TITLE_MARKERS:
            if rx.search(title):
                return "blocked", name
        if text and len(text) < INTERSTITIAL_MAX:
            for name, rx in WIDGET_MARKERS:
                if rx.search(text):
                    return "blocked", name
        if final_url and re.search(r"linkedin\.com/(authwall|login|checkpoint)|indeed\.com/auth|secure\.indeed\.com",
                                   final_url):
            return "blocked", "login_wall_redirect"
        if not text or len(text) < 200:
            return "empty", None
        return "ok", None

    def get(self, url: str, *, kind: str = "list", headers: dict | None = None, method: str = "GET") -> Response:
        hdrs = dict(UK_HEADERS)
        if headers:
            hdrs.update(headers)
        last: Response | None = None
        for attempt in range(1, self.s.max_attempts + 1):
            self.breaker.wait(self.stop, self.budget)
            if self.stop.is_set() or self.budget.exhausted():
                return last or Response(url, None, "", 0, 0, "error", error="budget_exhausted")
            self._pace()
            t0 = time.perf_counter()
            status = None
            text, nbytes, hdr, final_url, err = "", 0, {}, None, None
            if self.sticky_n > 0:
                client, tag, profile = self._thread_session()
                ephemeral = False
            else:
                tag, profile = None, random.choice(self.profiles)
                client, ephemeral = new_session(profile), True
            wire = _wire(client)
            if wire:
                wire.n = 0
            try:
                purl = self.proxy.url(tag) if self.proxy else None
                r = client.request(method, url, headers=hdrs, proxies={"http": purl, "https": purl} if purl else None,
                                   timeout=self.s.request_timeout_s, allow_redirects=True)
                status = r.status_code
                hdr = {k.lower(): v for k, v in r.headers.items()}
                nbytes = wire.n if wire and wire.n else _wire_bytes(client, r)
                text = r.text if isinstance(r.text, str) else r.content.decode("utf-8", "replace")
                final_url = str(r.url)
                if ephemeral:
                    client.close()
            except Exception as e:  # noqa: BLE001
                err = f"{type(e).__name__}: {e}"
                if self.proxy:
                    err = self.proxy.redact(err)
                err = err[:300]
                nbytes = wire.n if wire else 0
            latency = int((time.perf_counter() - t0) * 1000)
            self.budget.add(nbytes)
            outcome, reason = self.classify(status, text, hdr, final_url)
            if method == "HEAD" and outcome == "empty":
                outcome = "ok"
            if err:
                outcome, reason = "error", _error_class(err)
            self._log({"run_id": self.run_id, "ts": datetime.now(UTC), "source": self.source, "kind": kind,
                       "url": url, "attempt": attempt, "session_tag": f"{profile}:{tag}" if tag else profile,
                       "status": status, "bytes": nbytes, "latency_ms": latency, "outcome": outcome,
                       "block_reason": reason, "error": err})
            last = Response(url, status, text, nbytes, latency, outcome, reason, err, final_url, hdr)
            paused = self.breaker.record(outcome == "blocked")
            if paused:
                print(f"[{self.source}] {datetime.now().strftime('%H:%M:%S')} most recent requests blocked: "
                      f"pausing {paused:.0f}s", flush=True)
            if outcome in ("ok", "not_found", "empty"):
                return last
            if attempt == self.s.max_attempts:
                return last
            rate_signal = outcome == "blocked" or (err and re.search(r"ssl|eof|reset|timeout|timed out", err, re.I))
            if (outcome == "blocked" or err) and self.sticky_n > 0:
                self._drop_thread_session()
            first_of_session = getattr(self._tl, "count", 0) <= 1
            fresh_ip = self.proxy is not None and (self.sticky_n == 0 or bool(err) or first_of_session)
            base = (3.0 if fresh_ip else 20.0) if rate_signal else 5.0
            time.sleep(base * (2 ** (attempt - 1)) * random.uniform(0.8, 1.2))
        return last  # type: ignore[return-value]

    def _log(self, rec: dict) -> None:
        try:
            self.store.log_request(rec)
        except Exception as e:  # noqa: BLE001
            print(f"[warn] request log failed: {e}")
        if self._log_path:
            try:
                with open(self._log_path, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps({**rec, "ts": rec["ts"].isoformat()}, ensure_ascii=False) + "\n")
            except OSError:
                pass


_COMPRESSION = {"br": 0.15, "gzip": 0.22, "deflate": 0.22}


def _wire_bytes(session, r) -> int:
    """Fallback when the debug counter saw nothing: content-length, else the decoded size scaled by a typical
    ratio for the declared encoding; plus ~1 KB of headers both ways."""
    try:
        c = session.curl
        n = sum(int(c.getinfo(i)) for i in (CurlInfo.SIZE_DOWNLOAD_T, CurlInfo.HEADER_SIZE, CurlInfo.REQUEST_SIZE))
        if n > 0:
            return n
    except Exception:  # noqa: BLE001
        pass
    cl = r.headers.get("content-length")
    if cl and cl.isdigit():
        return int(cl) + 1000
    enc = (r.headers.get("content-encoding") or "").lower()
    return int(len(r.content) * _COMPRESSION.get(enc, 1.0)) + 1000


def _error_class(err: str) -> str:
    e = err.lower()
    if "timeout" in e or "timed out" in e:
        return "timeout"
    if "ssl" in e or "eof" in e:
        return "tls"
    if "proxy" in e or "407" in e:
        return "proxy"
    if "reset" in e or "connection" in e:
        return "connection"
    return "exception"
