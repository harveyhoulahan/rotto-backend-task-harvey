"""Rewrites output/jobs.jsonl and output/report.json atomically after every run."""
from __future__ import annotations

import json
import os
from datetime import datetime

from .db import EXPORT_FIELDS, Store, dumps


def write_exports(store: Store, out_dir: str, *, run_id: int, started_at: datetime, finished_at: datetime,
                  usd_per_gb: float, extra: dict | None = None) -> dict:
    os.makedirs(out_dir, exist_ok=True)
    jobs_path = os.path.join(out_dir, "jobs.jsonl")
    tmp = jobs_path + ".tmp"
    n = 0
    with open(tmp, "w", encoding="utf-8") as fh:
        for row in store.iter_export():
            fh.write(dumps({k: row.get(k) for k in EXPORT_FIELDS}) + "\n")
            n += 1
    os.replace(tmp, jobs_path)

    dup_path = os.path.join(out_dir, "duplicates.jsonl")
    with open(dup_path + ".tmp", "w", encoding="utf-8") as fh:
        for row in store.iter_links():
            fh.write(dumps(dict(row)) + "\n")
    os.replace(dup_path + ".tmp", dup_path)

    c = store.run_counts(run_id)
    gb = c["requests_bytes"] / 1e9
    report = {
        "started_at": started_at.isoformat(),
        "finished_at": finished_at.isoformat(),
        "requests_total": c["requests_total"],
        "requests_blocked": c["requests_blocked"],
        "requests_failed": c["requests_failed"],
        "requests_by_status": c["requests_by_status"],
        "jobs_by_source": c["jobs_by_source"],
        "duplicates_linked": c["duplicates_linked"],
        "jobs_new": c["jobs_new"],
        "jobs_removed": c["jobs_removed"],
        "jobs_changed": c["jobs_changed"],
        "estimated_cost_usd": round(gb * usd_per_gb, 4),
        "proxy_gb": round(gb, 4),
        "proxy_usd_per_gb_assumed": usd_per_gb,
        "distinct_canonical_jobs": c["distinct_canonical_jobs"],
        "jobs_reappeared": c["jobs_reappeared"],
        "rows_exported": n,
    }
    if extra:
        report.update(extra)
    rpath = os.path.join(out_dir, "report.json")
    with open(rpath + ".tmp", "w", encoding="utf-8") as fh:
        json.dump(report, fh, indent=2, ensure_ascii=False)
    os.replace(rpath + ".tmp", rpath)
    return report
