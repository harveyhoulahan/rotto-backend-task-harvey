"""`make test`: replay a lifecycle fixture through Store against an empty test database and check each run.

Fixture: {"runs": [{"name", "now", "observed": [job dicts], "removed": [{"id", "evidence"}],
"cut_short": bool, "expect": {"report": {...}, "jobs": [partial rows], "total_jobs", "live_jobs"}}]}.
An observation with a description is a detail fetch; without one it is a list-page sighting.
Expected values: null = IS NULL, "*" = IS NOT NULL, "$now" = the run's clock.
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone, timedelta
from decimal import Decimal
from urllib.parse import urlsplit, urlunsplit

from . import dedupe
from .config import settings
from .db import Store, job_id

JOB_KEYS = {"observed", "jobs", "listings", "results", "seen"}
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


def _norm_job(j: dict) -> dict:
    j = dict(j)
    if "id" in j and ("source" not in j or "source_job_id" not in j):
        src, _, sid = str(j["id"]).partition(":")
        j.setdefault("source", src)
        j.setdefault("source_job_id", sid)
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
    s = settings()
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
        for j in observed:
            j = _norm_job(j)
            store.observe(run_id, j, now, full=bool(j.get("description")))
        for r in removed:
            jid = r.get("id") or job_id(r["source"], str(r["source_job_id"]))
            store.mark_removed(run_id, jid, now, r.get("evidence") or r.get("reason") or "fixture")
        if not run.get("cut_short"):
            changes = dedupe.link(store.live_for_dedupe(), title_jaccard=s.dedupe_title_jaccard,
                                  desc_cosine=s.dedupe_desc_cosine, simhash_bits=s.dedupe_simhash_bits)
            store.set_canonical(changes)
        counts = store.run_counts(run_id)
        store.finish_run(run_id, now, "interrupted" if run.get("cut_short") else "ok", counts)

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
