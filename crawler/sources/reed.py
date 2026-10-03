"""Reed: town list pages newest first (25 structured cards each), then detail pages."""
from __future__ import annotations

import os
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
    parse = lambda card: (lambda html: P.parse_detail(html, card["url"], ctx.now))  # noqa: E731
    for town in ctx.store.order_queries("reed", UK_TOWNS):
        if not ctx.budget_left():
            break
        due = paginate(ctx, lambda p, t=town: list_url(t, p), P.parse_list,
                       max_pages=int(os.getenv("REED_MAX_PAGES", "10")), stop_when_known=True)
        ctx.log(f"{town}: {len(due)} details due")
        run_details(ctx, due, detail_url, parse)
        ctx.store.mark_query("reed", town, ctx.now, sum(1 for _, r in due if r == "new"))
    recheck_stale(ctx, detail_url, parse)
