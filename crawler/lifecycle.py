"""`make test`: replay a lifecycle fixture (Rotto's format) through the crawler's own persistence code.

Per run, at observed_at: each entry in details is a successful detail fetch and is stored like a detail page;
each id in discovered_source_job_ids without a detail is a list sighting; failed_detail_source_job_ids change
nothing; confirmed_removed_source_job_ids is the only removal evidence (absence never is, even when
discovery_complete). After the first application the expected report counts and rows are checked: exactly the
listed rows exist, fields match, and content_hash_equals_run names the earlier run whose hash a row still has (null
means new content). The run is then applied again: nothing may change and every count must be zero.
"""
from __future__ import annotations

import glob
import json
import os
import sys
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from urllib.parse import urlsplit, urlunsplit

from . import dedupe
from .config import settings
from .db import EXPORT_FIELDS, Store, job_id

COUNTS = ("jobs_new", "jobs_changed", "jobs_removed", "jobs_reappeared")


def _parse_ts(v):
    if v is None:
        return None
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=UTC)
    dt = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def test_dsn(main_dsn: str) -> str:
    t = os.getenv("TEST_DATABASE_URL")
    if not t:
        p = urlsplit(main_dsn)
        name = p.path.lstrip("/") or "rotto"
        t = urlunsplit((p.scheme, p.netloc, "/" + name + "_test", p.query, p.fragment))
    if t == main_dsn:
        sys.exit("refusing: test database equals the live database")
    return t


def _detail(d: dict, source: str | None) -> dict:
    job = dict(d)
    job.setdefault("source", source)
    job["source_job_id"] = str(job["source_job_id"])
    if isinstance(job.get("posted_at"), str):
        job["posted_at"] = _parse_ts(job["posted_at"])
    for k in ("salary_min", "salary_max"):
        if job.get(k) is not None:
            job[k] = Decimal(str(job[k]))
    if job.get("description"):
        job["simhash"] = dedupe.simhash64(job["description"])
    return job


def apply_run(store: Store, run: dict) -> dict:
    """One crawl run's observations, in the order a crawl produces them. -> the run's report counts."""
    now = _parse_ts(run["observed_at"])
    source = run.get("source")
    run_id = store.begin_run(now)
    detailed = set()
    for d in run.get("details") or []:
        job = _detail(d, source)
        store.observe(run_id, job, now, full=True)
        detailed.add(job_id(job["source"], job["source_job_id"]))
    for sid in run.get("discovered_source_job_ids") or []:
        jid = job_id(source, str(sid))
        if jid not in detailed:
            store.sight(run_id, jid, now)
    for sid in run.get("confirmed_removed_source_job_ids") or []:
        store.mark_removed(run_id, job_id(source, str(sid)), now, "removal confirmed by the source")
    dedupe.run(store, run_id, None, full=True, log=lambda *_: None)
    counts = store.run_counts(run_id)
    store.finish_run(run_id, now, "ok" if run.get("discovery_complete", True) else "incomplete", counts)
    return counts


def _matches(expected, actual) -> bool:
    if expected is None:
        return actual is None
    if actual is None:
        return False
    if isinstance(actual, datetime):
        try:
            return _parse_ts(expected) == actual
        except (ValueError, TypeError):
            return False
    if isinstance(actual, Decimal):
        try:
            return Decimal(str(expected)) == actual
        except InvalidOperation:
            return False
    return str(expected) == str(actual)


def _rows(store: Store) -> dict[str, dict]:
    with store.conn.cursor() as cur:
        cur.execute(f"SELECT {', '.join(EXPORT_FIELDS)} FROM jobs")
        return {r["id"]: dict(r) for r in cur.fetchall()}


def check(run: dict, counts: dict, rows: dict[str, dict], hashes: dict[str, dict[str, str]],
          previous: dict[str, str]) -> list[str]:
    exp = run.get("expected") or {}
    problems = []
    for k, v in (exp.get("report") or {}).items():
        if counts.get(k) != v:
            problems.append(f"report.{k}: expected {v}, got {counts.get(k)}")
    want = exp.get("rows")
    if want is not None:
        want = want if isinstance(want, dict) else {r["id"]: r for r in want}
        for extra in sorted(set(rows) - set(want)):
            problems.append(f"{extra}: row exists but is not expected")
        for jid, fields in want.items():
            row = rows.get(jid)
            if row is None:
                problems.append(f"{jid}: expected row missing")
                continue
            for k, v in fields.items():
                if k == "content_hash_equals_run":
                    if v is None:
                        if jid in previous and previous[jid] == row["content_hash"]:
                            problems.append(f"{jid}.content_hash: expected new content, unchanged since the last run")
                    elif hashes.get(v, {}).get(jid) != row["content_hash"]:
                        problems.append(f"{jid}.content_hash: expected the hash from run {v!r}")
                elif k not in row:
                    problems.append(f"{jid}.{k}: unknown column")
                elif not _matches(v, row[k]):
                    problems.append(f"{jid}.{k}: expected {v!r}, got {row[k]!r}")
    return problems


def run_fixture(path: str, dsn: str, verbose: bool = True) -> int:
    with open(path, encoding="utf-8") as fh:
        runs = json.load(fh)["runs"]
    store = Store(dsn)
    store.reset_for_tests()
    hashes: dict[str, dict[str, str]] = {}
    previous: dict[str, str] = {}
    failures = 0
    for i, run in enumerate(runs, 1):
        name = run.get("name") or f"run {i}"
        counts = apply_run(store, run)
        rows = _rows(store)
        problems = check(run, counts, rows, hashes, previous)
        hashes[name] = previous = {jid: r["content_hash"] for jid, r in rows.items()}
        again = apply_run(store, run)
        problems += [f"second application: {k} = {again[k]}, expected 0" for k in COUNTS if again.get(k)]
        after = _rows(store)
        for jid in sorted(set(rows) | set(after)):
            if rows.get(jid) != after.get(jid):
                diff = [k for k in EXPORT_FIELDS if (rows.get(jid) or {}).get(k) != (after.get(jid) or {}).get(k)]
                problems.append(f"second application changed {jid}: {diff or 'row added or removed'}")
        if verbose:
            summary = " ".join(f"{k.removeprefix('jobs_')}={counts[k]}" for k in COUNTS)
            print(f"[{'FAIL' if problems else 'ok'}] {name}: {summary} rows={len(rows)}"
                  + ("; re-applied, nothing changed" if not problems else ""))
            for p in problems:
                print(f"       - {p}")
        failures += len(problems)
    store.close()
    return failures


def main() -> None:
    if os.getenv("FIXTURE_PATH"):
        paths = [os.environ["FIXTURE_PATH"]]
    else:
        paths = sorted(glob.glob(os.path.join("tests", "fixtures", "*.json")))
    dsn = test_dsn(settings().database_url)
    failures = 0
    for path in paths:
        print(path)
        failures += run_fixture(path, dsn)
    if failures:
        print(f"\n{failures} mismatch(es)")
        sys.exit(1)
    print("\nlifecycle fixtures passed" if len(paths) > 1 else "\nlifecycle fixture passed")


if __name__ == "__main__":
    main()
