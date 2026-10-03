"""LinkedIn: guest search fragments (10 cards, start <= 990) by UK town, then keyword facets nationwide,
then jobPosting fragments for details. Fresh IP per request."""
from __future__ import annotations

import os
from urllib.parse import urlencode

from ..parse import linkedin as P
from .base import Ctx, paginate, recheck_stale, run_details
from .queries import CITIES, KEYWORDS, UK_TOWNS

SEARCH = "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search"
POSTING = "https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{}"
PAGE = 10
TPR = os.getenv("LINKEDIN_TPR", "r604800")


def search_url(location: str, keywords: str, page: int) -> str:
    return SEARCH + "?" + urlencode({"keywords": keywords, "location": location, "f_TPR": TPR,
                                     "sortBy": "DD", "start": page * PAGE})


def detail_url(card: dict) -> str:
    return POSTING.format(card["source_job_id"])


def queries() -> list[str]:
    out = ["United Kingdom|"] + [f"{t}, United Kingdom|" for t in UK_TOWNS]
    out += [f"United Kingdom|{kw}" for kw in KEYWORDS if kw]
    return out + [f"{c}, United Kingdom|{kw}" for kw in KEYWORDS if kw for c in CITIES[:25]]


def crawl(ctx: Ctx) -> None:
    parse = lambda card: (lambda html: P.parse_posting(html, card["source_job_id"], ctx.now))  # noqa: E731
    for q in ctx.store.order_queries("linkedin", queries()):
        if not ctx.budget_left():
            break
        loc, kw = q.split("|", 1)
        due = paginate(ctx, lambda p, loc=loc, kw=kw: search_url(loc, kw, p), P.parse_search,
                       max_pages=100, stop_when_known=ctx.store.has_run("linkedin", q), parallel=ctx.workers or ctx.s.workers)
        ctx.log(f"{loc} / '{kw}': {len(due)} details due")
        run_details(ctx, due, detail_url, parse)
        ctx.store.mark_query("linkedin", q, ctx.now, sum(1 for _, r in due if r == "new"))
    recheck_stale(ctx, detail_url, parse)
