"""`make crawl`: one incremental run over the configured boards, then dedupe and export."""
from __future__ import annotations

import argparse
import os
import signal
import sys
import threading
import traceback
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

from . import dedupe
from .config import load_proxy, settings
from .db import LockedStore, Store
from .embed import Embedder
from .http import Budget, Fetcher
from .report import write_exports
from .sources import indeed, linkedin, reed
from .sources.base import Ctx

SOURCES = {"reed": reed, "linkedin": linkedin, "indeed": indeed}
# Measured first-sweep yields (new jobs, bytes) used until a board has a run of its own: Reed ~170k jobs/GB on
# job JSON and 500-card pages, LinkedIn ~45k, Indeed ~23k.
PRIOR_YIELDS = {"reed": (170, 1_000_000), "linkedin": (45, 1_000_000), "indeed": (23, 1_000_000)}


def auto_shares(yields: dict[str, tuple[int, int]], names: list[str], floor: float) -> dict[str, float]:
    """Byte share per board = floor + (1 - n*floor) * its share of measured yield (new jobs per byte, last run).
    Every board keeps `floor` so lifecycle checks continue; the rest follows where bytes buy the most jobs."""
    y = {n: (yields.get(n, (0, 0))[0] / yields[n][1]) if yields.get(n, (0, 0))[1] else 0.0 for n in names}
    total = sum(y.values())
    if not total or len(names) * floor >= 1:
        return {n: 1 / len(names) for n in names}
    return {n: round(floor + (1 - len(names) * floor) * y[n] / total, 4) for n in names}


def run_budget_mb(max_mb: float, yields: dict[str, tuple[int, int]], reference_per_gb: float, floor: float) -> float:
    """Spend in proportion to how productive the last run was: max_mb scaled by (new jobs per GB) / reference,
    clamped to [floor, 1]. With no reference or no history the ceiling applies."""
    new = sum(n for n, _ in yields.values())
    nbytes = sum(b for _, b in yields.values())
    if not reference_per_gb or not nbytes:
        return max_mb
    factor = min(1.0, max(floor, (new / (nbytes / 1e9)) / reference_per_gb))
    return round(max_mb * factor, 1)


def paced_budget_mb(target_gb: float, used_gb: float, deadline: datetime, now: datetime, period_s: float) -> float:
    """Spread what is left of a byte target evenly over the runs left before a deadline. A run that underspends
    leaves more for the next; the last run before the deadline may spend everything left."""
    left_mb = max(0.0, (target_gb - used_gb) * 1000)
    runs_left = (deadline - now).total_seconds() / period_s
    return round(left_mb if runs_left <= 1 else left_mb / runs_left, 1)


def crawl_source(name: str, dsn: str, run_id: int, now: datetime, s, proxy, budget: Budget, stop: threading.Event,
                 log_dir: str, share: float) -> dict:
    module = SOURCES[name]
    store = LockedStore(Store(dsn))
    fetcher = Fetcher(source=name, proxy=proxy, settings=s, store=store, run_id=run_id, budget=budget,
                      log_path=os.path.join(log_dir, f"requests-{run_id}.jsonl"))
    fetcher.budget = Budget(int(budget.max_bytes * share), budget.max_seconds)
    fetcher.stop = stop
    ctx = Ctx(source=name, store=store, fetcher=fetcher, run_id=run_id, now=now, s=s,
              workers=int(os.getenv(f"WORKERS_{name.upper()}", s.workers)),
              max_details=int(os.getenv(f"MAX_DETAILS_{name.upper()}", s.max_details_per_source)),
              stale_recheck=int(os.getenv(f"STALE_RECHECK_{name.upper()}", s.stale_recheck_per_source)))
    try:
        module.crawl(ctx)
    except Exception as e:  # noqa: BLE001
        ctx.stats["error"] = f"{type(e).__name__}: {proxy.redact(str(e)) if proxy else e}"[:500]
        traceback.print_exc()
    finally:
        store.close()
    return ctx.stats


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--export-only", action="store_true", help="rewrite output files from the DB, no crawling")
    ap.add_argument("--sources", default=None, help="comma list, overrides SOURCES env")
    ap.add_argument("--allow-no-proxy", action="store_true", help="crawl from this machine's own IP")
    ap.add_argument("--relink", action="store_true", help="recompute canonical ids over all live rows, no crawling")
    args = ap.parse_args()

    s = settings()
    os.makedirs(s.log_dir, exist_ok=True)
    store = Store(s.database_url)
    store.migrate()
    started = datetime.now(UTC)
    interrupted = store.close_interrupted_runs(started)
    if interrupted:
        print(f"closed {interrupted} interrupted run(s); their rows are kept, nothing was removed")

    run_id = store.begin_run(started)
    sources = [x.strip() for x in (args.sources or ",".join(s.sources)).split(",") if x.strip()]
    stats: dict = {}
    status = "ok"
    if args.relink:
        with store.conn.cursor() as cur:
            cur.execute("UPDATE jobs SET canonical_job_id = id")
            cur.execute("DELETE FROM dedupe_links")
        store.conn.commit()
        dedupe.run(store, run_id, Embedder.from_env(), full=True)
        status = "relink"
    elif not args.export_only:
        proxy = load_proxy()
        used_gb = store.total_bytes() / 1e9 + s.proxy_gb_unlogged
        if s.max_total_gb and used_gb >= s.max_total_gb:
            store.finish_run(run_id, datetime.now(UTC), "proxy cap", {})
            print(f"proxy cap: {used_gb:.2f} GB used >= MAX_TOTAL_GB={s.max_total_gb}; nothing was requested")
            return 3
        if proxy is None and not args.allow_no_proxy:
            store.finish_run(run_id, datetime.now(UTC), "no_proxy", {})
            print("No proxy configured: set PROXY_URL or PROXY_HOST/PROXY_PORT/PROXY_USERNAME/PROXY_PASSWORD "
                  "(or pass --allow-no-proxy to crawl from this machine's own IP). Nothing was requested.")
            return 2
        prev = store.last_finished_run()
        yields = {**PRIOR_YIELDS, **(store.source_yields(prev) if prev else {})}
        if s.spend_target_gb and s.spend_by:
            deadline = datetime.fromisoformat(s.spend_by)
            run_mb = min(s.max_run_mb, paced_budget_mb(s.spend_target_gb, used_gb, deadline, started, s.loop_period_s))
        else:
            run_mb = run_budget_mb(s.max_run_mb, yields, s.reference_new_per_gb, s.min_run_fraction)
        print(f"run {run_id}: sources={sources} proxy={'yes' if proxy else 'NO'} "
              f"budget={run_mb:.0f}MB/{s.max_run_minutes:.0f}min details<={s.max_details_per_source}/source")
        budget = Budget(int(run_mb * 1e6), s.max_run_minutes * 60)
        shares = s.source_shares or auto_shares(yields, sources, s.share_floor)
        print(f"byte shares: {shares}")
        stop = threading.Event()

        def _sig(signum, _frame):
            print(f"signal {signum}: finishing cleanly (rows kept, exports rewritten)")
            stop.set()

        signal.signal(signal.SIGINT, _sig)
        signal.signal(signal.SIGTERM, _sig)
        with ThreadPoolExecutor(max_workers=len(sources)) as pool:
            futs = {name: pool.submit(crawl_source, name, s.database_url, run_id, started, s, proxy, budget, stop,
                                      s.log_dir, shares.get(name, 1 / len(sources)))
                    for name in sources if name in SOURCES}
            stats["shares"] = shares
            stats["budget_mb"] = run_mb
            for name, f in futs.items():
                stats[name] = f.result()
        if stop.is_set():
            status = "interrupted"
        elif budget.exhausted() or all(st.get("stop_reason") for k, st in stats.items() if k in SOURCES):
            reasons = ", ".join(f"{k} {v.get('stop_reason')}" for k, v in stats.items() if k in SOURCES)
            status = "stopped: " + (budget.exhausted() or reasons)

        dedupe.run(store, run_id, Embedder.from_env())

    finished = datetime.now(UTC)
    report = write_exports(store, s.output_dir, run_id=run_id, started_at=started, finished_at=finished,
                           usd_per_gb=s.proxy_usd_per_gb, extra={"status": status, "sources": stats})
    store.finish_run(run_id, finished, status, report)
    store.close()
    print(f"run {run_id} {status}: new={report['jobs_new']} changed={report['jobs_changed']} "
          f"removed={report['jobs_removed']} linked={report['duplicates_linked']} "
          f"requests={report['requests_total']} blocked={report['requests_blocked']} "
          f"gb={report['proxy_gb']} est_usd={report['estimated_cost_usd']}")
    print(f"jobs_by_source={report['jobs_by_source']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
