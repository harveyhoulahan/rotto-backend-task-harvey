"""Shared crawl loop against the test database with a fake fetcher: refresh policy, removal evidence, blocks."""
import threading
from datetime import datetime, timedelta, timezone

import psycopg
import pytest

from crawler.config import settings
from crawler.db import Store
from crawler.http import Budget, Response
from crawler.lifecycle import test_dsn as resolve_test_dsn
from crawler.sources.base import Ctx, fetch_detail, needs_detail, paginate, recheck_stale

DSN = resolve_test_dsn(settings().database_url)
NOW = datetime(2026, 10, 3, 12, 0, tzinfo=timezone.utc)
DESC = "Band 5 staff nurse for the medical ward. Full training, NHS pension, 37.5 hours per week."


def _available() -> bool:
    try:
        psycopg.connect(DSN, connect_timeout=2).close()
        return True
    except Exception:
        return False


pytestmark = pytest.mark.skipif(not _available(), reason="test database not reachable")


class FakeFetcher:
    def __init__(self, responses: dict[str, Response]):
        self.responses = responses
        self.calls: list[str] = []
        self.stop = threading.Event()
        self.budget = Budget(10**9, 3600)

    def get(self, url, kind="list", headers=None, retry_not_found=False):
        self.calls.append(url)
        return self.responses.get(url, Response(url, 404, "", 0, 1, "not_found"))

    def rotate(self):
        pass


def ok(url, text):
    return Response(url, 200, text, len(text), 10, "ok")


def card(i, **kw):
    return {"source": "reed", "source_job_id": str(i), "url": f"https://r/jobs/x/{i}", "title": f"Nurse {i}",
            "company": "Trust", "location": "Leeds", **kw}


def parse_ok(html):
    return {"status": "ok", "job": {"description": html, "location": "Leeds, West Yorkshire"}}


@pytest.fixture
def ctx():
    store = Store(DSN)
    store.reset_for_tests()
    run = store.begin_run(NOW)
    c = Ctx(source="reed", store=store, fetcher=FakeFetcher({}), run_id=run, now=NOW, s=settings())
    yield c
    store.close()


def test_needs_detail_policy():
    assert needs_detail(None, card(1), NOW, 3) == "new"
    st = {"removed_at": None, "detail_fetched_at": NOW - timedelta(days=1), "list_hash": "x"}
    assert needs_detail(st, card(1), NOW, 3) == "list fields changed"
    from crawler.db import list_hash
    st["list_hash"] = list_hash(card(1))
    assert needs_detail(st, card(1), NOW, 3) is None
    st["detail_fetched_at"] = NOW - timedelta(days=4)
    assert needs_detail(st, card(1), NOW, 3) == "periodic refresh"
    st["removed_at"] = NOW
    assert needs_detail(st, card(1), NOW, 3) == "reappeared"


def test_paginate_reconciles_and_fetch_detail_stores(ctx):
    ctx.fetcher.responses = {"list?p=0": ok("list?p=0", "p0"), "list?p=1": ok("list?p=1", "p1"),
                             "https://r/jobs/x/1": ok("https://r/jobs/x/1", DESC), "https://r/jobs/x/2": ok("https://r/jobs/x/2", DESC)}
    pages = {"p0": [card(1)], "p1": [card(2)], "": []}
    due = paginate(ctx, lambda p: f"list?p={p}", lambda html: pages.get(html, []), max_pages=5)
    assert [r for _, r in due] == ["new", "new"]
    assert fetch_detail(ctx, card(1), "https://r/jobs/x/1", parse_ok) == "stored"
    assert ctx.store.get("reed:1")["description"] == DESC
    assert fetch_detail(ctx, card(2), "https://r/jobs/x/2", lambda h: {"status": "ok", "job": {"description": h, "location": "Dublin, Ireland"}}) == "skipped_non_uk"
    assert ctx.store.get("reed:2") is None


def test_removal_only_with_evidence(ctx):
    ctx.fetcher.responses = {"https://r/jobs/x/1": ok("https://r/jobs/x/1", DESC)}
    fetch_detail(ctx, card(1), "https://r/jobs/x/1", parse_ok)
    ctx.fetcher.responses["https://r/jobs/x/1"] = Response("https://r/jobs/x/1", 403, "", 0, 1, "blocked", "http_403")
    assert fetch_detail(ctx, card(1), "https://r/jobs/x/1", parse_ok) == "blocked"
    assert ctx.store.get("reed:1")["removed_at"] is None
    ctx.fetcher.responses["https://r/jobs/x/1"] = ok("https://r/jobs/x/1", "expired")
    assert fetch_detail(ctx, card(1), "https://r/jobs/x/1", lambda h: {"status": "removed", "evidence": "expired page"}) == "removed"
    assert ctx.store.get("reed:1")["removed_at"] is not None
    ctx.fetcher.responses["https://r/jobs/x/1"] = ok("https://r/jobs/x/1", DESC)
    assert fetch_detail(ctx, card(1), "https://r/jobs/x/1", parse_ok) == "stored"
    assert ctx.store.get("reed:1")["removed_at"] is None


def test_recheck_stale_uses_not_found_as_evidence(ctx):
    ctx.fetcher.responses = {"https://r/jobs/x/1": ok("https://r/jobs/x/1", DESC), "https://r/jobs/x/2": ok("https://r/jobs/x/2", DESC)}
    for i in (1, 2):
        fetch_detail(ctx, card(i), f"https://r/jobs/x/{i}", parse_ok)
    ctx.now = NOW + timedelta(days=5)
    ctx.fetcher.responses = {"https://r/jobs/x/2": ok("https://r/jobs/x/2", DESC)}  # job 1 now 404s
    recheck_stale(ctx, lambda c: c["url"], lambda c: parse_ok)
    assert ctx.store.get("reed:1")["removed_at"] is not None
    assert ctx.store.get("reed:2")["removed_at"] is None
    assert ctx.store.get("reed:2")["last_seen_at"] == ctx.now
