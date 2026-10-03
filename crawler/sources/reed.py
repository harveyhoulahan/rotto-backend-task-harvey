"""Reed: town list pages newest first, then Reed's own sitemap of keyword-by-location searches (tens of
thousands of URLs, refreshed weekly), then detail pages. Stale rows are re-checked with HEAD (410 = gone)."""
from __future__ import annotations

import html
import json
import os
import re
import time
from urllib.parse import urlencode

from ..parse import reed as P
from .base import Ctx, paginate, recheck_stale, run_details
from .queries import UK_TOWNS

CACHE = os.getenv("REED_QUERY_CACHE", os.path.join("data", "reed_search_urls.json"))
CACHE_TTL_S = 7 * 86400
_LOC = re.compile(r"<loc>([^<]+)</loc>")


def slug(town: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", town.lower()).strip("-")


def town_url(town: str) -> str:
    return f"{P.BASE}/jobs/jobs-in-{slug(town)}"


def page_url(base: str, page: int) -> str:
    q = {"sortby": "DisplayDate"}
    if page:
        q["pageno"] = page + 1
    return f"{base}{'&' if '?' in base else '?'}{urlencode(q)}"


def detail_url(card: dict) -> str:
    return card["url"]


def sitemap_search_urls(xml: str) -> list[str]:
    """Search URLs from a Reed job-searches sitemap, HTML-unescaped, de-duplicated, order kept."""
    out: dict[str, None] = {}
    for u in _LOC.findall(xml or ""):
        u = html.unescape(u)
        if re.search(r"reed\.co\.uk/jobs/[a-z0-9-]+-jobs(?:-in-[a-z0-9-]+)?\?", u):
            out[u] = None
    return list(out)


def _load_sitemap_queries(ctx: Ctx) -> list[str]:
    try:
        with open(CACHE, encoding="utf-8") as fh:
            cached = json.load(fh)
        if time.time() - cached.get("fetched_at", 0) < CACHE_TTL_S:
            return cached["urls"]
    except (OSError, ValueError, KeyError):
        pass
    r = ctx.fetcher.get(f"{P.BASE}/sitemap.xml", kind="sitemap")
    if not r.ok:
        return []
    urls: list[str] = []
    for child in [u for u in _LOC.findall(r.text) if "job-searches" in u]:
        if not ctx.budget_left():
            break
        c = ctx.fetcher.get(child, kind="sitemap")
        if c.ok:
            urls.extend(sitemap_search_urls(c.text))
    if urls:
        os.makedirs(os.path.dirname(CACHE) or ".", exist_ok=True)
        with open(CACHE, "w", encoding="utf-8") as fh:
            json.dump({"fetched_at": time.time(), "urls": urls}, fh)
        ctx.log(f"sitemap: {len(urls)} search URLs cached")
    return urls


def crawl(ctx: Ctx) -> None:
    parse = lambda card: (lambda html_: P.parse_detail(html_, card["url"], ctx.now))  # noqa: E731
    depth = int(os.getenv("REED_MAX_PAGES", "10"))
    recheck_stale(ctx, detail_url, parse, head=True)
    queries = [town_url(t) for t in UK_TOWNS] + _load_sitemap_queries(ctx)
    for base in ctx.store.order_queries("reed", queries):
        if not ctx.budget_left():
            break
        due = paginate(ctx, lambda p, b=base: page_url(b, p), P.parse_list, max_pages=depth,
                       stop_when_known=ctx.store.has_run("reed", base))
        ctx.log(f"{base.replace(P.BASE + '/jobs/', '')[:60]}: {len(due)} details due")
        run_details(ctx, due, detail_url, parse)
        ctx.store.mark_query("reed", base, ctx.now, sum(1 for _, r in due if r == "new"))
