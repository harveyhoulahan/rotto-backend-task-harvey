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
WIDE_TPR = os.getenv("LINKEDIN_WIDE_TPR", "r2592000")
STOP_AFTER_EMPTY = int(os.getenv("LINKEDIN_STOP_AFTER_EMPTY", "5"))


def search_url(location: str, keywords: str, page: int, tpr: str = TPR) -> str:
    return SEARCH + "?" + urlencode({"keywords": keywords, "location": location, "f_TPR": tpr,
                                     "sortBy": "DD", "start": page * PAGE})


def detail_url(card: dict) -> str:
    return POSTING.format(card["source_job_id"])


def queries() -> list[str]:
    """Each search on the past 30 days first (location|keywords|window), then on the past week as a cheap freshness
    revisit (location|keywords). Live jobs posted 8-30 days ago never appear in a one-week search: on sample
    searches 55% of 30-day cards were unseen against 10-30% of one-week cards."""
    out = ["United Kingdom|"] + [f"{t}, United Kingdom|" for t in UK_TOWNS]
    out += [f"United Kingdom|{kw}" for kw in KEYWORDS if kw]
    out += [f"{c}, United Kingdom|{kw}" for kw in KEYWORDS if kw for c in CITIES[:25]]
    return [f"{q}|{WIDE_TPR}" for q in out] + out if WIDE_TPR else out


def crawl(ctx: Ctx) -> None:
    parse = lambda card: (lambda html: P.parse_posting(html, card["source_job_id"], ctx.now))  # noqa: E731
    recheck_stale(ctx, detail_url, parse)
    for q in ctx.store.order_queries("linkedin", queries()):
        if not ctx.budget_left():
            break
        loc, kw, *window = q.split("|")
        tpr = window[0] if window else TPR
        due = paginate(ctx, lambda p, loc=loc, kw=kw, tpr=tpr: search_url(loc, kw, p, tpr), P.parse_search,
                       max_pages=100, stop_when_known=ctx.store.has_run("linkedin", q), parallel=STOP_AFTER_EMPTY,
                       stop_after_empty=STOP_AFTER_EMPTY)
        ctx.log(f"{loc} / '{kw}' {tpr}: {len(due)} details due")
        run_details(ctx, due, detail_url, parse)
        ctx.store.mark_query("linkedin", q, ctx.now, sum(1 for _, r in due if r == "new"))
