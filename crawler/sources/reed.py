"""Reed: town list pages newest first (25 structured cards each), then detail pages."""
from __future__ import annotations

import re
from urllib.parse import urlencode

from ..parse import reed as P
from .base import Ctx, paginate, recheck_stale, run_details
from .queries import UK_TOWNS


def slug(town: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", town.lower()).strip("-")


def list_url(town: str, page: int) -> str:
    q = {"sortby": "DisplayDate"}
    if page:
        q["pageno"] = page + 1
    return f"{P.BASE}/jobs/jobs-in-{slug(town)}?{urlencode(q)}"


def detail_url(card: dict) -> str:
    return card["url"]


def crawl(ctx: Ctx) -> None:
    due = []
    for town in UK_TOWNS:
        if not ctx.budget_left():
            break
        d = paginate(ctx, lambda p, t=town: list_url(t, p), P.parse_list,
                     max_pages=ctx.s.max_list_pages_per_query, stop_when_known=True)
        due.extend(d)
        ctx.log(f"{town}: {len(d)} details due (total {len(due)})")
    ctx.log(f"list phase done: {ctx.stats['list_pages']} pages, {ctx.stats['cards']} cards, {len(due)} details due")
    parse = lambda card: (lambda html: P.parse_detail(html, card["url"], ctx.now))  # noqa: E731
    run_details(ctx, due, detail_url, parse)
    recheck_stale(ctx, detail_url, parse)
