"""Indeed UK: logged-out users get page 1 only (15 cards), so coverage comes from many location x keyword
queries, fetched in parallel; descriptions come batched from rpc/jobdescs. Search is not login-gated,
viewjob and the homepage are, and only document-style headers pass Cloudflare."""
from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlencode

from ..db import list_hash
from ..parse import indeed as P
from .base import Ctx, reconcile_cards, store_full
from .queries import CITIES, KEYWORDS, UK_TOWNS

BATCH = int(os.getenv("INDEED_DESC_BATCH", "15"))
REVISIT_HOURS = float(os.getenv("INDEED_REVISIT_HOURS", "2"))
DESC_BYTES = 35_000
FROMAGE = os.getenv("INDEED_FROMAGE", "3")
RELEVANCE_FROMAGE = os.getenv("INDEED_RELEVANCE_FROMAGE", "14")


def search_url(location: str, keywords: str, relevance: bool = False) -> str:
    """Logged out, a search shows page 1 only: 15 jobs. Sorted by date that is the newest 15; sorted by relevance
    over two weeks it is a different 15 (measured: 61% unseen against 24%), so each search has two views."""
    order = {"fromage": RELEVANCE_FROMAGE} if relevance else {"sort": "date", "fromage": FROMAGE}
    return f"{P.BASE}/jobs?" + urlencode({"q": keywords, "l": location, **order})


def descs_url(jks: list[str]) -> str:
    return f"{P.BASE}/rpc/jobdescs?jks=" + ",".join(jks)


def queries() -> list[str]:
    towns = [f"{t}|" for t in UK_TOWNS]
    big = [f"{c}|{kw}" for kw in KEYWORDS if kw for c in CITIES[:40]]
    rest = [f"{t}|{kw}" for kw in KEYWORDS if kw for t in UK_TOWNS if t not in CITIES[:40]]
    rel = lambda qs: [f"{q}|relevance" for q in qs]  # noqa: E731
    return towns + big + rel(towns) + rel(big) + rest + rel(rest)


def crawl(ctx: Ctx) -> None:
    ordered = ctx.store.order_queries("indeed", queries(), now=ctx.now, revisit_hours=REVISIT_HOURS)
    due: dict[str, dict] = {}
    expired: list[str] = []
    done = 0

    def search(q: str):
        if not ctx.budget_left():
            return q, None
        loc, kw, *view = q.split("|")
        return q, ctx.fetcher.get(search_url(loc, kw, relevance=bool(view)), kind="list")

    def reserve_needed() -> bool:
        """Stop searching while there is still budget for the descriptions of the jobs already found."""
        b = ctx.fetcher.budget
        return b.max_bytes - b.bytes <= (len(due) // BATCH + 1) * DESC_BYTES + ctx.s.workers * 4 * 130_000

    with ThreadPoolExecutor(max_workers=ctx.s.workers) as pool:
        for start in range(0, len(ordered), ctx.s.workers * 4):
            if not ctx.budget_left() or reserve_needed():
                break
            for q, r in pool.map(search, ordered[start:start + ctx.s.workers * 4]):
                if r is None:
                    continue
                ctx.stats["list_pages"] += 1
                if r.outcome != "ok":
                    ctx.log(f"{q}: {r.outcome} {r.block_reason or r.error or ''}")
                    continue
                cards = P.parse_search(r.text, ctx.now)
                expired.extend(c["source_job_id"] for c in cards if c["_expired"])
                new = 0
                for card, reason in reconcile_cards(ctx, [c for c in cards if not c["_expired"]]):
                    due.setdefault(card["source_job_id"], card)
                    new += reason == "new"
                ctx.store.mark_query("indeed", q, ctx.now, new)
                done += 1
            if len(due) >= BATCH:
                _fetch_descriptions(ctx, due, pool, full_only=True)
            if done and done % 50 < ctx.s.workers * 4:
                ctx.log(f"{done} searches, {ctx.stats['cards']} cards, {ctx.stats['details']} descriptions stored")
        _fetch_descriptions(ctx, due, pool)
    for jk in expired:
        jid = f"indeed:{jk}"
        if ctx.store.get(jid) is not None and ctx.store.mark_removed(ctx.run_id, jid, ctx.now, "indeed search card: expired flag"):
            ctx.stats["removed"] += 1
    ctx.log(f"done: {ctx.stats['list_pages']} searches, {ctx.stats['cards']} cards, {ctx.stats['details']} descriptions, "
            f"{ctx.stats['removed']} removed, events {ctx.stats['events']}")


def _fetch_descriptions(ctx: Ctx, due: dict[str, dict], pool: ThreadPoolExecutor, full_only: bool = False) -> None:
    jks = list(due)
    if full_only:
        jks = jks[:len(jks) // BATCH * BATCH]
    chunks = [jks[i:i + BATCH] for i in range(0, len(jks), BATCH)]

    def fetch(chunk):
        if not ctx.budget_left():
            return chunk, None
        return chunk, ctx.fetcher.get(descs_url(chunk), kind="detail")

    for chunk, r in pool.map(fetch, chunks):
        if r is None:
            continue
        ctx.details_fetched += 1
        if r.outcome != "ok" and not (r.status == 200 and r.text.startswith("{")):
            ctx.log(f"jobdescs batch {r.outcome} {r.block_reason or r.error or ''}")
            continue
        descs = P.parse_jobdescs(r.text)
        for jk in chunk:
            card = due.pop(jk, None)
            desc = descs.get(jk)
            if card and desc:
                ctx.stats["details"] += 1
                job = {**card, "description": desc, "list_hash": list_hash(card)}
                footer = P.footer_fields(desc)
                if job.get("work_type") is None and footer.get("work_type"):
                    job["work_type"] = footer["work_type"]
                if job.get("salary_min") is None and job.get("salary_max") is None and "salary_min" in footer:
                    job.update(salary_min=footer["salary_min"], salary_max=footer["salary_max"], salary_period=footer["salary_period"])
                store_full(ctx, job)
            elif card:
                ctx.stats["desc_missing"] = ctx.stats.get("desc_missing", 0) + 1
