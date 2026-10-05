"""Reed: town list pages newest first, then Reed's own sitemap of keyword-by-location searches (tens of
thousands of URLs, refreshed weekly). Details come from the job JSON the site itself loads (~5 KB, logged out),
falling back to the job page (~110 KB) if that fails. Stale rows are re-checked with HEAD (404/410 = gone)."""
from __future__ import annotations

import html
import json
import os
import re
import time
import uuid
from urllib.parse import urlencode

from ..parse import reed as P
from .base import Ctx, fetch_detail, paginate, recheck_stale, run_details
from .queries import UK_TOWNS

CACHE = os.getenv("REED_QUERY_CACHE", os.path.join("data", "reed_search_urls.json"))
CACHE_TTL_S = 7 * 86400
_LOC = re.compile(r"<loc>([^<]+)</loc>")


def slug(town: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", town.lower()).strip("-")


def town_url(town: str) -> str:
    return f"{P.BASE}/jobs/jobs-in-{slug(town)}"


TAKE = int(os.getenv("REED_TAKE", "500"))
STOP_AFTER_EMPTY = int(os.getenv("REED_STOP_AFTER_EMPTY", "2"))


def page_url(base: str, page: int) -> str:
    """Newest first, TAKE cards per page: Reed honours large pages (500 cards ~ 270 KB, against 25 ~ 125 KB)."""
    q = {"sortby": "DisplayDate", "take": TAKE}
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


def api_headers() -> dict:
    return {"Accept": "application/json", "x-correlation-id": str(uuid.uuid4()),
            "x-correlation-source-id": "web-jobseeker-jobs"}


def fetch_job(ctx: Ctx, card: dict) -> str:
    """Job JSON first; the page carries the same data, so an API error or an unexpected shape falls back to it."""
    res = fetch_detail(ctx, card, P.api_url(card["source_job_id"]),
                       lambda text: P.parse_api(text, card["url"], ctx.now),
                       headers=api_headers(), gone=lambda body: "Job not found" in body)
    if res in ("error", "unknown"):
        ctx.stats["api_fallback"] = ctx.stats.get("api_fallback", 0) + 1
        res = fetch_detail(ctx, card, card["url"], lambda html_: P.parse_detail(html_, card["url"], ctx.now))
    return res


def crawl(ctx: Ctx) -> None:
    parse = lambda card: (lambda html_: P.parse_detail(html_, card["url"], ctx.now))  # noqa: E731
    depth = int(os.getenv("REED_MAX_PAGES", str(max(1, 10_000 // TAKE))))
    recheck_stale(ctx, detail_url, parse, head=True)
    queries = [town_url(t) for t in UK_TOWNS] + _load_sitemap_queries(ctx)
    for base in ctx.store.order_queries("reed", queries):
        if not ctx.budget_left():
            break
        due = paginate(ctx, lambda p, b=base: page_url(b, p), P.parse_list, max_pages=depth,
                       stop_when_known=ctx.store.has_run("reed", base), stop_after_empty=STOP_AFTER_EMPTY)
        ctx.log(f"{base.replace(P.BASE + '/jobs/', '')[:60]}: {len(due)} details due")
        run_details(ctx, due, detail_url, parse, fetch=lambda card: fetch_job(ctx, card))
        ctx.store.mark_query("reed", base, ctx.now, sum(1 for _, r in due if r == "new"))
