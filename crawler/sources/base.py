"""Shared crawl loop: list pages -> reconcile -> due details -> reconcile or removal evidence -> stale re-check."""
from __future__ import annotations

import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from .. import dedupe
from ..config import Settings
from ..db import Store, job_id, list_hash
from ..http import Fetcher
from ..parse.common import is_uk_workplace


@dataclass
class Ctx:
    source: str
    store: Store
    fetcher: Fetcher
    run_id: int
    now: datetime
    s: Settings
    details_fetched: int = 0
    workers: int = 0
    max_details: int = 0
    stale_recheck: int = 0
    lock: threading.Lock = field(default_factory=threading.Lock)
    stats: dict = field(default_factory=lambda: {
        "list_pages": 0, "cards": 0, "details": 0, "removed": 0, "skipped_non_uk": 0,
        "events": {}, "stop_reason": None})

    def log(self, msg: str) -> None:
        print(f"[{self.source}] {datetime.now().strftime('%H:%M:%S')} {msg}", flush=True)

    def budget_left(self) -> bool:
        if self.fetcher.stop.is_set():
            self.stats["stop_reason"] = "stopped"
            return False
        if self.fetcher.budget.exhausted():
            self.stats["stop_reason"] = self.fetcher.budget.exhausted()
            return False
        if self.details_fetched >= (self.max_details or self.s.max_details_per_source):
            self.stats["stop_reason"] = "detail cap"
            return False
        return True

    def count(self, event: str) -> None:
        with self.lock:
            self.stats["events"][event] = self.stats["events"].get(event, 0) + 1


def needs_detail(state: dict | None, card: dict, now: datetime, refresh_days: float) -> str | None:
    if state is None:
        return "new"
    if state["removed_at"] is not None:
        return "reappeared"
    if state["detail_fetched_at"] is None:
        return "no detail yet"
    if state["list_hash"] and state["list_hash"] != list_hash(card):
        return "list fields changed"
    if now - state["detail_fetched_at"] > timedelta(days=refresh_days):
        return "periodic refresh"
    return None


def reconcile_cards(ctx: Ctx, cards: list[dict]) -> list[tuple[dict, str]]:
    if not cards:
        return []
    states = ctx.store.states(ctx.source, [c["source_job_id"] for c in cards])
    due = []
    for card in cards:
        st = states.get(job_id(ctx.source, card["source_job_id"]))
        reason = needs_detail(st, card, ctx.now, ctx.s.detail_refresh_days)
        if st is not None and reason == "list fields changed":
            ctx.store.sight(ctx.run_id, st["id"], ctx.now)
            ctx.count("seen")
        elif st is not None:
            ctx.count(ctx.store.observe(ctx.run_id, _public(card), ctx.now, full=False))
        if reason:
            due.append((card, reason))
        ctx.stats["cards"] += 1
    return due


def _public(job: dict) -> dict:
    return {k: v for k, v in job.items() if not k.startswith("_")}


def fetch_detail(ctx: Ctx, card: dict, url: str, parse: Callable[[str], dict], *, kind: str = "detail",
                 headers: dict | None = None, gone: Callable[[str], bool] | None = None) -> str:
    """-> stored | removed | blocked | error | unknown | skipped_non_uk | budget. With `gone`, a 404/410 is removal
    evidence only if its body says the job is gone (an API answering 404 for a changed route is an error)."""
    if not ctx.budget_left():
        return "budget"
    r = ctx.fetcher.get(url, kind=kind, headers=headers)
    ctx.details_fetched += 1
    ctx.stats["details"] += 1
    jid = job_id(ctx.source, card["source_job_id"])
    if r.outcome == "not_found" and gone is not None and not gone(r.text):
        return "error"
    if r.outcome == "not_found":
        evidence = f"http_{r.status} on detail page"
        if ctx.store.get(jid) is not None and ctx.store.mark_removed(ctx.run_id, jid, ctx.now, evidence):
            ctx.stats["removed"] += 1
        return "removed"
    if r.outcome != "ok":
        return "blocked" if r.outcome == "blocked" else "error"
    parsed = parse(r.text)
    if parsed["status"] == "removed":
        if ctx.store.get(jid) is not None and ctx.store.mark_removed(ctx.run_id, jid, ctx.now, parsed["evidence"]):
            ctx.stats["removed"] += 1
        return "removed"
    if parsed["status"] != "ok":
        return "unknown"
    job = dict(card, list_hash=list_hash(card) if card.get("title") else None)
    job.update({k: v for k, v in parsed["job"].items() if v is not None or k not in job})
    if card.get("_posted_exact") and card.get("posted_at"):
        job["posted_at"] = card["posted_at"]
    return store_full(ctx, job)


def store_full(ctx: Ctx, job: dict) -> str:
    if not is_uk_workplace(job.get("location"), job.get("description"), job.get("_remote"), job.get("_country")):
        ctx.stats["skipped_non_uk"] += 1
        samples = ctx.stats.setdefault("non_uk_samples", [])
        if len(samples) < 25:
            samples.append(job.get("location"))
        return "skipped_non_uk"
    job["simhash"] = dedupe.simhash64(job.get("description"))
    ev = ctx.store.observe(ctx.run_id, _public(job) | {"simhash": job["simhash"]}, ctx.now, full=True)
    ctx.count(ev)
    return "stored"


def head_check(ctx: Ctx, card: dict, url: str) -> str:
    """HEAD a detail URL: 404/410 is removal evidence, 200 just refreshes last_seen_at.
    -> live | removed | blocked | error"""
    if not ctx.budget_left():
        return "budget"
    r = ctx.fetcher.get(url, kind="recheck", method="HEAD")
    jid = job_id(ctx.source, card["source_job_id"])
    if r.outcome == "not_found":
        if ctx.store.mark_removed(ctx.run_id, jid, ctx.now, f"http_{r.status} on HEAD of detail page"):
            ctx.stats["removed"] += 1
        return "removed"
    if r.outcome != "ok":
        return "blocked" if r.outcome == "blocked" else "error"
    ctx.store.sight(ctx.run_id, jid, ctx.now)
    return "live"


def recheck_stale(ctx: Ctx, url_for: Callable[[dict], str], parse_for: Callable[[dict], Callable[[str], dict]],
                  *, head: bool = False) -> None:
    before = ctx.now - timedelta(days=ctx.s.stale_recheck_days)
    rows = ctx.store.stale_candidates(ctx.source, before, ctx.stale_recheck or ctx.s.stale_recheck_per_source)
    if not rows:
        return
    ctx.log(f"re-checking {len(rows)} stale rows (unseen since {before.date()})")
    outcomes: dict[str, int] = {}
    halt = threading.Event()
    blocks = [0]

    def one(row):
        if halt.is_set() or not ctx.budget_left():
            return "skipped"
        card = {"source": ctx.source, "source_job_id": row["source_job_id"], "url": row["url"]}
        if head:
            res = head_check(ctx, card, url_for(card))
        else:
            res = fetch_detail(ctx, card, url_for(card), parse_for(card), kind="recheck")
        with ctx.lock:
            blocks[0] = blocks[0] + 1 if res == "blocked" else 0
            if blocks[0] >= 8:
                halt.set()
        return res

    t0 = time.monotonic()
    with ThreadPoolExecutor(max_workers=ctx.workers or ctx.s.workers) as pool:
        for res in pool.map(one, rows):
            outcomes[res] = outcomes.get(res, 0) + 1
    ctx.log(f"stale re-check outcomes: {outcomes} in {time.monotonic() - t0:.0f}s")


def paginate(ctx: Ctx, pages: Callable[[int], str], parse_list: Callable[[str], list[dict]], *,
             max_pages: int, kind: str = "list", stop_when_known: bool = False, parallel: int = 1,
             stop_after_empty: int = 0) -> list[tuple[dict, str]]:
    """Walk a newest-first query, `parallel` pages per batch, reconciled in page order. With stop_when_known,
    stop once a page past the second holds nothing new, since older pages were covered by a previous run
    (lifecycle of those rows is handled by re-checks); batches shrink to 3 then so little is over-fetched.
    On a first sweep, stop_after_empty ends it after that many pages in a row with no new job: a search that
    overlaps others (a town inside a city's radius) stops early, a productive one still goes deep."""
    due: list[tuple[dict, str]] = []
    seen_ids: set[str] = set()
    empty_run = 0
    width = min(3 if stop_when_known else max(1, parallel), max_pages)
    page = 0
    with ThreadPoolExecutor(max_workers=width) as pool:
        while page < max_pages and ctx.budget_left():
            batch = list(range(page, min(page + width, max_pages)))
            fetched = pool.map(lambda n: ctx.fetcher.get(pages(n), kind=kind), batch)
            for p, r in zip(batch, fetched, strict=True):
                ctx.stats["list_pages"] += 1
                if r.outcome in ("blocked", "error"):
                    ctx.log(f"list page {p} {r.outcome} ({r.block_reason or r.error}); ending this query")
                    return due
                if r.outcome in ("empty", "not_found"):
                    return due
                new = [c for c in parse_list(r.text) if c["source_job_id"] not in seen_ids]
                if not new:
                    return due
                seen_ids.update(c["source_job_id"] for c in new)
                page_due = reconcile_cards(ctx, new)
                due.extend(page_due)
                found_new = any(reason == "new" for _, reason in page_due)
                if stop_when_known and p >= 2 and not found_new:
                    return due
                empty_run = 0 if found_new else empty_run + 1
                if stop_after_empty and not stop_when_known and empty_run >= stop_after_empty:
                    return due
            page = batch[-1] + 1
    return due


def run_details(ctx: Ctx, due: list[tuple[dict, str]], url_for: Callable[[dict], str],
                parse_for: Callable[[dict], Callable[[str], dict]], fetch: Callable[[dict], str] | None = None) -> None:
    cards = list({card["source_job_id"]: card for card, _ in due}.values())
    if not cards:
        return
    outcomes: dict[str, int] = {}
    t0 = time.monotonic()
    blocks = 0

    def one(card):
        if not ctx.budget_left():
            return "budget"
        return fetch(card) if fetch else fetch_detail(ctx, card, url_for(card), parse_for(card))

    with ThreadPoolExecutor(max_workers=ctx.workers or ctx.s.workers) as pool:
        for res in pool.map(one, cards):
            outcomes[res] = outcomes.get(res, 0) + 1
            blocks = blocks + 1 if res == "blocked" else 0
            if blocks >= 8:
                ctx.log("8 consecutive blocks on detail pages; pausing 60s")
                time.sleep(60)
                blocks = 0
    ctx.log(f"details: {outcomes} in {time.monotonic() - t0:.0f}s")
