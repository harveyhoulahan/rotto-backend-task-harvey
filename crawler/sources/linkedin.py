"""LinkedIn: guest search fragments (10 cards, start <= 990) by UK town, then keyword facets nationwide,
then jobPosting fragments for details. Fresh IP per request."""
from __future__ import annotations

import os
from urllib.parse import urlencode

from ..parse import linkedin as P
from .base import Ctx, paginate, recheck_stale, run_details
from .queries import KEYWORDS, UK_TOWNS

SEARCH = "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search"
POSTING = "https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{}"
PAGE = 10
TPR = os.getenv("LINKEDIN_TPR", "r86400")


def search_url(location: str, keywords: str, page: int) -> str:
    return SEARCH + "?" + urlencode({"keywords": keywords, "location": location, "f_TPR": TPR,
                                     "sortBy": "DD", "start": page * PAGE})


def detail_url(card: dict) -> str:
    return POSTING.format(card["source_job_id"])


def queries():
    yield "United Kingdom", ""
    for town in UK_TOWNS:
        yield f"{town}, United Kingdom", ""
    for kw in KEYWORDS:
        if kw:
            yield "United Kingdom", kw


def crawl(ctx: Ctx) -> None:
    due = []
    for loc, kw in queries():
        if not ctx.budget_left():
            break
        d = paginate(ctx, lambda p, l=loc, k=kw: search_url(l, k, p), P.parse_search,
                     max_pages=min(ctx.s.max_list_pages_per_query, 100), stop_when_known=True)
        due.extend(d)
        ctx.log(f"{loc} / '{kw}': {len(d)} details due (total {len(due)})")
    ctx.log(f"list phase done: {ctx.stats['list_pages']} fragments, {ctx.stats['cards']} cards, {len(due)} due")
    parse = lambda card: (lambda html: P.parse_posting(html, card["source_job_id"], ctx.now))  # noqa: E731
    run_details(ctx, due, detail_url, parse)
    recheck_stale(ctx, detail_url, parse)
