"""Runtime settings, all from environment variables. Proxy credentials are never logged."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from urllib.parse import quote, urlsplit


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except ValueError:
        return default


@dataclass(frozen=True)
class Proxy:
    scheme: str
    host: str
    port: int
    username: str
    password: str

    def url(self, session_tag: str | None = None) -> str:
        user = self.username + (f"-sessid-{session_tag}" if session_tag else "")
        minutes = os.getenv("PROXY_SESSION_MINUTES")
        if session_tag and minutes:
            user += f"-sesstime-{int(minutes)}"
        return f"{self.scheme}://{quote(user, safe='')}:{quote(self.password, safe='')}@{self.host}:{self.port}"

    def redact(self, text: str) -> str:
        out = str(text)
        for secret in (self.password, self.username):
            if secret:
                out = out.replace(secret, "***")
        return out


def load_proxy() -> Proxy | None:
    raw = os.getenv("PROXY_URL")
    if raw:
        p = urlsplit(raw if "://" in raw else "http://" + raw)
        user = p.username or os.getenv("PROXY_USERNAME")
        pw = p.password or os.getenv("PROXY_PASSWORD")
        if p.hostname and user and pw:
            return Proxy(p.scheme or "http", p.hostname, p.port or 7777, user, pw)
        return None
    host = (os.getenv("PROXY_HOST") or "").strip()
    user = os.getenv("PROXY_USERNAME")
    pw = os.getenv("PROXY_PASSWORD")
    if not (host and user and pw):
        return None
    p = urlsplit(host if "://" in host else "http://" + host)
    if not p.hostname:
        return None
    return Proxy(p.scheme or "http", p.hostname, p.port or _env_int("PROXY_PORT", 7777), user, pw)


@dataclass(frozen=True)
class Settings:
    database_url: str = field(default_factory=lambda: os.getenv(
        "DATABASE_URL", "postgresql://rotto:rotto@localhost:5432/rotto"))
    sources: tuple[str, ...] = field(default_factory=lambda: tuple(
        s.strip() for s in os.getenv("SOURCES", "reed,linkedin,indeed").split(",") if s.strip()))
    output_dir: str = field(default_factory=lambda: os.getenv("OUTPUT_DIR", "output"))
    log_dir: str = field(default_factory=lambda: os.getenv("LOG_DIR", "logs"))

    detail_refresh_days: float = field(default_factory=lambda: _env_float("DETAIL_REFRESH_DAYS", 3.0))
    stale_recheck_days: float = field(default_factory=lambda: _env_float("STALE_RECHECK_DAYS", 2.0))
    stale_recheck_per_source: int = field(default_factory=lambda: _env_int("STALE_RECHECK_PER_SOURCE", 300))

    max_details_per_source: int = field(default_factory=lambda: _env_int("MAX_DETAILS_PER_SOURCE", 2000))
    max_run_mb: float = field(default_factory=lambda: _env_float("MAX_RUN_MB", 1500.0))
    max_run_minutes: float = field(default_factory=lambda: _env_float("MAX_RUN_MINUTES", 180.0))

    workers: int = field(default_factory=lambda: _env_int("WORKERS", 4))
    min_interval_s: float = field(default_factory=lambda: _env_float("MIN_INTERVAL_S", 0.6))
    jitter_s: float = field(default_factory=lambda: _env_float("JITTER_S", 0.8))
    max_attempts: int = field(default_factory=lambda: _env_int("MAX_ATTEMPTS", 3))
    request_timeout_s: float = field(default_factory=lambda: _env_float("REQUEST_TIMEOUT_S", 30.0))
    proxy_usd_per_gb: float = field(default_factory=lambda: _env_float("PROXY_USD_PER_GB", 8.0))
    source_shares: dict = field(default_factory=lambda: _shares(os.getenv("SOURCE_SHARES", "auto")))
    share_floor: float = field(default_factory=lambda: _env_float("SHARE_FLOOR", 0.10))
    max_total_gb: float = field(default_factory=lambda: _env_float("MAX_TOTAL_GB", 0.0))
    reference_new_per_gb: float = field(default_factory=lambda: _env_float("REFERENCE_NEW_PER_GB", 0.0))
    min_run_fraction: float = field(default_factory=lambda: _env_float("MIN_RUN_FRACTION", 0.4))
    spend_target_gb: float = field(default_factory=lambda: _env_float("SPEND_TARGET_GB", 0.0))
    spend_by: str = field(default_factory=lambda: os.getenv("SPEND_BY", ""))
    proxy_gb_unlogged: float = field(default_factory=lambda: _env_float("PROXY_GB_UNLOGGED", 0.0))
    loop_period_s: float = field(default_factory=lambda: _env_float("LOOP_PERIOD_S", 3600.0))


def _shares(raw: str) -> dict:
    out = {}
    for part in raw.split(","):
        if "=" in part:
            k, v = part.split("=", 1)
            try:
                out[k.strip()] = float(v)
            except ValueError:
                pass
    return out


def settings() -> Settings:
    return Settings()
