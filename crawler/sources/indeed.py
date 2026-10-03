"""Indeed UK: logged-out users get page 1 only (15 cards), so coverage comes from many location x keyword
queries; descriptions come batched from rpc/jobdescs. The homepage and viewjob are gated, search is not."""
from __future__ import annotations

import os
from urllib.parse import urlencode

from ..parse import indeed as P
from .base import Ctx, reconcile_cards, store_full
from .queries import KEYWORDS, UK_TOWNS

BATCH = int(os.getenv("INDEED_DESC_BATCH", "15"))
FROMAGE = os.getenv("INDEED_FROMAGE", "1")


def search_url(location: str, keywords: str) -> str:
    return f"{P.BASE}/jobs?" + urlencode({"q": keywords, "l": location, "sort": "date", "fromage": FROMAGE})


def descs_url(jks: list[str]) -> str:
    return f"{P.BASE}/rpc/jobdescs?jks=" + ",".join(jks)


def queries() -> list[str]:
    return [f"{loc}|{kw}" for kw in KEYWORDS for loc in UK_TOWNS]


def crawl(ctx: Ctx) -> None:
    due: dict[str, dict] = {}
    expired: list[str] = []
    done = 0
    for q in ctx.store.order_queries("indeed", queries()):
        if not ctx.budget_left():
            break
        loc, kw = q.split("|", 1)
        r = ctx.fetcher.get(search_url(loc, kw), kind="list")
        ctx.stats["list_pages"] += 1
        if r.outcome != "ok":
            ctx.log(f"{loc} / '{kw}': {r.outcome} {r.block_reason or r.error or ''}")
            if r.outcome == "blocked":
                ctx.fetcher.rotate()
            continue
        cards = P.parse_search(r.text, ctx.now)
        live = [c for c in cards if not c["_expired"]]
        expired.extend(c["source_job_id"] for c in cards if c["_expired"])
        new = 0
        for card, reason in reconcile_cards(ctx, live):
            due.setdefault(card["source_job_id"], card)
            new += reason == "new"
        ctx.store.mark_query("indeed", q, ctx.now, new)
        done += 1
        if len(due) >= BATCH * 4:
            _fetch_descriptions(ctx, due)
        if done % 25 == 0:
            ctx.log(f"{done} searches, {ctx.stats['cards']} cards, {ctx.stats['details']} descriptions stored")
    _fetch_descriptions(ctx, due)
    for jk in expired:
        jid = f"indeed:{jk}"
        if ctx.store.get(jid) is not None and ctx.store.mark_removed(ctx.run_id, jid, ctx.now, "indeed search card: expired flag"):
            ctx.stats["removed"] += 1
    ctx.log(f"done: {ctx.stats['list_pages']} searches, {ctx.stats['cards']} cards, {ctx.stats['details']} descriptions, "
            f"{ctx.stats['removed']} removed, events {ctx.stats['events']}")


def _fetch_descriptions(ctx: Ctx, due: dict[str, dict]) -> None:
    jks = list(due)
    for i in range(0, len(jks), BATCH):
        if not ctx.budget_left():
            return
        chunk = jks[i:i + BATCH]
        r = ctx.fetcher.get(descs_url(chunk), kind="detail")
        ctx.details_fetched += 1
        if r.outcome != "ok" and not (r.status == 200 and r.text.startswith("{")):
            ctx.log(f"jobdescs batch {r.outcome} {r.block_reason or r.error or ''}")
            if r.outcome == "blocked":
                ctx.fetcher.rotate()
            continue
        descs = P.parse_jobdescs(r.text)
        for jk in chunk:
            card = due.pop(jk)
            desc = descs.get(jk)
            if not desc:
                continue
            ctx.stats["details"] += 1
            store_full(ctx, {**card, "description": desc})
