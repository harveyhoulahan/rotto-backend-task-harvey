"""`make test`: replay a lifecycle fixture through Store against an empty test database and check each run.

Fixture: {"runs": [{"name", "now", "observed": [job dicts], "removed": [{"id", "evidence"} or "id"],
"cut_short": bool, "expect": {"report": {...}, "jobs": [partial rows], "total_jobs", "live_jobs"}}]}.
An observation is what the crawler saw: the fields it carries are applied, absent fields are left alone, so a bare
{"id"} is a sighting. An observation with an HTTP status is a fetch result: 404/410 or an expired flag is removal
evidence; a block or error changes nothing. Expected values: null = IS NULL, "*" = IS NOT NULL, "$now" = run clock.
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from urllib.parse import urlsplit, urlunsplit

from . import dedupe
from .config import settings
from .db import Store, job_id

JOB_KEYS = {"observed", "jobs", "listings", "results", "seen"}
CUT_KEYS = ("cut_short", "interrupted", "partial", "incomplete", "aborted")
GONE_STATUS = {404, 410}
FAILED_STATUS = {401, 403, 429, 500, 502, 503, 504, 999}
REMOVED_KEYS = {"removed", "not_found", "expired", "removals"}
EXPECT_KEYS = {"expect", "expected", "assert", "assertions"}


def _first(d: dict, keys: set, default):
    for k in keys:
        if k in d:
            return d[k]
    return default


def _parse_ts(v):
    if v is None:
        return None
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
    s = str(v).replace("Z", "+00:00")
    dt = datetime.fromisoformat(s)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def test_dsn(main_dsn: str) -> str:
    t = os.getenv("TEST_DATABASE_URL")
    if not t:
        p = urlsplit(main_dsn)
        name = p.path.lstrip("/") or "rotto"
        t = urlunsplit((p.scheme, p.netloc, "/" + name + "_test", p.query, p.fragment))
    if t == main_dsn:
        sys.exit("refusing: test database equals the live database")
    return t


def _status(j: dict) -> int | None:
    for k in ("status", "http_status", "status_code"):
        if str(j.get(k, "")).isdigit():
            return int(j[k])
    return None


def _norm_job(j: dict, exists: bool) -> dict:
    j = dict(j)
    if "id" in j and ("source" not in j or "source_job_id" not in j):
        src, _, sid = str(j["id"]).partition(":")
        j.setdefault("source", src)
        j.setdefault("source_job_id", sid)
    for k in ("id", "status", "http_status", "status_code", "expired", "removed", "blocked", "error", "evidence"):
        j.pop(k, None)
    if not exists:
        j.setdefault("url", f"https://example.invalid/{j['source']}/{j['source_job_id']}")
        j.setdefault("title", "")
    if "posted_at" in j and isinstance(j["posted_at"], str):
        j["posted_at"] = _parse_ts(j["posted_at"])
    for k in ("salary_min", "salary_max"):
        if j.get(k) is not None and not isinstance(j[k], Decimal):
            j[k] = Decimal(str(j[k]))
    if j.get("description"):
        j["simhash"] = dedupe.simhash64(j["description"])
    return j


def _matches(expected, actual, now: datetime) -> bool:
    if expected == "*":
        return actual is not None
    if expected == "$now":
        return actual is not None and abs(_parse_ts(actual) - now) < timedelta(seconds=1)
    if expected is None:
        return actual is None
    if isinstance(actual, datetime):
        try:
            return abs(_parse_ts(expected) - actual) < timedelta(seconds=1)
        except (ValueError, TypeError):
            return False
    if isinstance(actual, Decimal):
        try:
            return Decimal(str(expected)) == actual
        except Exception:
            return False
    return str(expected) == str(actual)


def run_fixture(path: str, dsn: str, verbose: bool = True) -> int:
    with open(path, encoding="utf-8") as fh:
        fx = json.load(fh)
    runs = fx.get("runs") or fx.get("crawls") or fx
    if not isinstance(runs, list):
        sys.exit("fixture has no runs list")
    store = Store(dsn)
    store.reset_for_tests()
    failures = 0
    base_now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    for i, run in enumerate(runs, 1):
        name = run.get("name") or f"run {i}"
        now = _parse_ts(run.get("now") or run.get("at")) or (base_now + timedelta(days=i))
        run_id = store.begin_run(now)
        observed = _first(run, JOB_KEYS, []) or []
        removed = _first(run, REMOVED_KEYS, []) or []
        for raw in observed:
            jid = raw.get("id") or job_id(raw["source"], str(raw["source_job_id"]))
            status = _status(raw)
            if status in GONE_STATUS or raw.get("expired") is True or raw.get("removed") is True:
                store.mark_removed(run_id, jid, now, raw.get("evidence") or (f"http_{status}" if status else "expired"))
                continue
            if status in FAILED_STATUS or raw.get("blocked") or raw.get("error"):
                continue
            store.observe(run_id, _norm_job(raw, store.get(jid) is not None), now, full=True)
        for r in removed:
            r = {"id": r} if isinstance(r, str) else r
            jid = r.get("id") or job_id(r["source"], str(r["source_job_id"]))
            store.mark_removed(run_id, jid, now, r.get("evidence") or r.get("reason") or "fixture")
        if not any(run.get(k) for k in CUT_KEYS):
            dedupe.run(store, run_id, None, full=True, log=lambda *_: None)
        counts = store.run_counts(run_id)
        store.finish_run(run_id, now, "interrupted" if any(run.get(k) for k in CUT_KEYS) else "ok", counts)

        exp = _first(run, EXPECT_KEYS, {}) or {}
        problems = []
        exp_report = exp.get("report") or exp.get("counts") or {}
        for k, v in exp_report.items():
            if k in counts and counts[k] != v:
                problems.append(f"report.{k}: expected {v}, got {counts[k]}")
            elif k not in counts:
                problems.append(f"report.{k}: not produced by this crawler (got keys {sorted(counts)})")
        for ej in exp.get("jobs") or exp.get("rows") or []:
            jid = ej.get("id") or job_id(ej["source"], str(ej["source_job_id"]))
            row = store.get(jid)
            if row is None:
                problems.append(f"{jid}: expected row missing")
                continue
            for k, v in ej.items():
                if k in ("id", "source", "source_job_id"):
                    continue
                if k not in row:
                    problems.append(f"{jid}.{k}: unknown column")
                elif not _matches(v, row[k], now):
                    problems.append(f"{jid}.{k}: expected {v!r}, got {row[k]!r}")
        if "total_jobs" in exp:
            with store.conn.cursor() as cur:
                cur.execute("SELECT COUNT(*) AS n FROM jobs")
                n = cur.fetchone()["n"]
            if n != exp["total_jobs"]:
                problems.append(f"total_jobs: expected {exp['total_jobs']}, got {n}")
        if "live_jobs" in exp:
            with store.conn.cursor() as cur:
                cur.execute("SELECT COUNT(*) AS n FROM jobs WHERE removed_at IS NULL")
                n = cur.fetchone()["n"]
            if n != exp["live_jobs"]:
                problems.append(f"live_jobs: expected {exp['live_jobs']}, got {n}")
        status = "FAIL" if problems else "ok"
        if verbose:
            print(f"[{status}] {name}: new={counts['jobs_new']} changed={counts['jobs_changed']} "
                  f"removed={counts['jobs_removed']} linked={counts['duplicates_linked']}")
            for p in problems:
                print(f"       - {p}")
        failures += len(problems)
    store.close()
    return failures


def main() -> None:
    path = os.getenv("FIXTURE_PATH") or os.path.join("tests", "fixtures", "lifecycle.json")
    dsn = test_dsn(settings().database_url)
    failures = run_fixture(path, dsn)
    if failures:
        print(f"\n{failures} mismatch(es)")
        sys.exit(1)
    print("\nlifecycle fixture passed")


if __name__ == "__main__":
    main()
