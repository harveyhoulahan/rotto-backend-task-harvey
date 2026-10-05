"""
Self-audit: re-fetch a random sample of live rows per board through the proxy, re-parse with the current
parsers and diff every exported field against what is stored. Mirrors the grader's accuracy check.

    .venv/bin/python tools/audit.py --n 25            # 25 live rows per board
"""
from __future__ import annotations

import argparse
import os
import sys
from datetime import UTC, datetime
from urllib.parse import urlencode

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from crawler.config import load_proxy, settings  # noqa: E402
from crawler.db import Store  # noqa: E402
from crawler.http import Budget, Fetcher  # noqa: E402
from crawler.parse import indeed, linkedin, reed  # noqa: E402
from crawler.sources.indeed import descs_url  # noqa: E402
from crawler.sources.linkedin import POSTING  # noqa: E402

FIELDS = ["title", "company", "location", "work_type", "salary_min", "salary_max", "salary_period", "description"]


def norm(v):
    if v is None:
        return None
    s = " ".join(str(v).split())
    try:
        return float(s)
    except ValueError:
        return s


def indeed_live(f: Fetcher, r: dict, now: datetime) -> dict:
    """Indeed job pages are login-gated for scripts, so find the job's card again (logged out, a search shows 15
    jobs: try its title by relevance and by date, title and company, the company's newest, then the title anywhere)
    and combine it with its description exactly as the crawler does."""
    loc, company = r.get("location") or "", r.get("company") or ""
    tries = [({"q": r["title"], "l": loc}), ({"q": r["title"], "l": loc, "sort": "date"}),
             ({"q": f"{r['title']} {company}", "l": loc}), ({"q": company, "l": loc, "sort": "date"}),
             ({"q": r["title"]})]
    card = None
    for params in tries:
        resp = f.get(f"{indeed.BASE}/jobs?" + urlencode(params), kind="audit")
        if resp.ok:
            cards = indeed.parse_search(resp.text, now)
            card = next((c for c in cards if c["source_job_id"] == r["source_job_id"]), None)
        if card:
            break
    if card is None:
        return {"status": "unknown"}
    if card.get("_expired"):
        return {"status": "removed"}
    resp = f.get(descs_url([r["source_job_id"]]), kind="audit")
    desc = (indeed.parse_jobdescs(resp.text) if resp.ok else {}).get(r["source_job_id"])
    if not desc:
        return {"status": "unknown"}
    job = {k: v for k, v in card.items() if not k.startswith("_")} | {"description": desc}
    footer = indeed.footer_fields(desc)
    if job.get("work_type") is None and footer.get("work_type"):
        job["work_type"] = footer["work_type"]
    if job.get("salary_min") is None and job.get("salary_max") is None and "salary_min" in footer:
        job.update({k: footer[k] for k in ("salary_min", "salary_max", "salary_period")})
    return {"status": "ok", "job": job}


def no_page(resp) -> dict:
    return {"status": "removed" if resp.outcome == "not_found" else "unknown"}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=25)
    ap.add_argument("--sources", default="reed,linkedin,indeed")
    args = ap.parse_args()
    s = settings()
    store = Store(s.database_url)
    proxy = load_proxy()
    if proxy is None:
        sys.exit("no proxy configured")
    run_id = store.begin_run(datetime.now(UTC))
    budget = Budget(10**9, 3600)
    now = datetime.now(UTC)
    total = mismatched = removed = unknown = 0
    for source in args.sources.split(","):
        with store.conn.cursor() as cur:
            cur.execute("SELECT * FROM jobs WHERE source=%s AND removed_at IS NULL ORDER BY random() LIMIT %s",
                        (source, args.n))
            rows = cur.fetchall()
        f = Fetcher(source=source, proxy=proxy, settings=s, store=store, run_id=run_id, budget=budget)
        for r in rows:
            total += 1
            if source == "reed":
                resp = f.get(r["url"], kind="audit")
                parsed = reed.parse_detail(resp.text, r["url"], now) if resp.ok else no_page(resp)
            elif source == "linkedin":
                resp = f.get(POSTING.format(r["source_job_id"]), kind="audit")
                parsed = linkedin.parse_posting(resp.text, r["source_job_id"], now) if resp.ok else no_page(resp)
            else:
                resp = None
                parsed = indeed_live(f, r, now)
            if parsed["status"] == "removed":
                removed += 1
                print(f"{r['id']}: now removed on the board")
                continue
            if parsed["status"] != "ok":
                unknown += 1
                why = f"{resp.outcome} {resp.block_reason or resp.error or ''}" if resp else "card not found by search"
                print(f"{r['id']}: could not verify ({why})")
                continue
            diffs = {k: (norm(r.get(k)), norm(parsed["job"].get(k))) for k in FIELDS
                     if k in parsed["job"] and norm(r.get(k)) != norm(parsed["job"].get(k))}
            if diffs:
                mismatched += 1
                print(f"{r['id']}: " + "; ".join(f"{k}: stored={a!r} live={b!r}"[:160] for k, (a, b) in diffs.items()))
    matched = total - mismatched - removed - unknown
    print(f"\n{total} checked: {matched} match, {mismatched} differ, {removed} removed since, {unknown} unverifiable")
    store.finish_run(run_id, datetime.now(UTC), "audit", {"checked": total, "mismatched": mismatched})
    store.close()
    return 1 if mismatched else 0


if __name__ == "__main__":
    sys.exit(main())
