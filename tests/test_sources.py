"""Shared crawl loop against the test database with a fake fetcher: refresh policy, removal evidence, blocks."""
import threading
from datetime import datetime, timedelta, timezone

import psycopg
import pytest

from crawler.config import settings
from crawler.db import Store
from crawler.http import Budget, Response
from crawler.lifecycle import test_dsn as resolve_test_dsn
from crawler.sources.base import (
    Ctx,
    fetch_detail,
    head_check,
    needs_detail,
    paginate,
    recheck_stale,
    reconcile_cards,
)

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

    def get(self, url, kind="list", headers=None, method="GET"):
        self.calls.append(f"{method} {url}" if method != "GET" else url)
        return self.responses.get(url, Response(url, 404, "", 0, 1, "not_found"))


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
    st["list_hash"] = None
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


def test_list_sighting_keeps_detail_values_when_card_unchanged(ctx):
    url = "https://r/jobs/x/9"
    ctx.fetcher.responses[url] = ok(url, DESC)
    assert fetch_detail(ctx, card(9), url, parse_ok) == "stored"
    row = ctx.store.get("reed:9")
    assert row["location"] == "Leeds, West Yorkshire"
    assert ctx.store.observe(ctx.run_id, card(9), NOW + timedelta(hours=1), full=False) == "seen"
    row = ctx.store.get("reed:9")
    assert row["location"] == "Leeds, West Yorkshire" and row["last_seen_at"] == NOW + timedelta(hours=1)
    assert needs_detail(ctx.store.states("reed", ["9"])["reed:9"], card(9), NOW, 3) is None
    assert ctx.store.observe(ctx.run_id, card(9, title="Senior Nurse 9"), NOW, full=False) == "changed"
    assert needs_detail(ctx.store.states("reed", ["9"])["reed:9"], card(9), NOW, 3) == "list fields changed"


def test_head_check_marks_gone_and_touches_live(ctx):
    live, gone = "https://r/jobs/x/20", "https://r/jobs/x/21"
    for u, i in ((live, 20), (gone, 21)):
        ctx.fetcher.responses[u] = ok(u, DESC)
        assert fetch_detail(ctx, card(i), u, parse_ok) == "stored"
    ctx.fetcher.responses[live] = Response(live, 200, "", 0, 1, "ok")
    ctx.fetcher.responses[gone] = Response(gone, 410, "", 0, 1, "not_found")
    later = NOW + timedelta(days=3)
    ctx.now = later
    assert head_check(ctx, card(20), live) == "live"
    assert head_check(ctx, card(21), gone) == "removed"
    assert ctx.store.get("reed:20")["last_seen_at"] == later and ctx.store.get("reed:20")["removed_at"] is None
    assert ctx.store.get("reed:21")["removed_at"] == later
    assert ctx.fetcher.calls[-2:] == [f"HEAD {live}", f"HEAD {gone}"]


def test_paginate_parallel_keeps_page_order_and_stops_at_empty_page(ctx):
    ctx.fetcher.responses = {f"list?p={p}": ok(f"list?p={p}", f"p{p}") for p in range(6)}
    pages = {f"p{p}": [card(10 + p)] for p in range(4)}
    due = paginate(ctx, lambda p: f"list?p={p}", lambda html: pages.get(html, []), max_pages=20, parallel=4)
    assert [c["source_job_id"] for c, _ in due] == ["10", "11", "12", "13"]
    assert set(ctx.fetcher.calls) <= {f"list?p={p}" for p in range(8)}
    assert ctx.stats["list_pages"] <= 8


def test_wire_counter_counts_headers_body_and_tls_only():
    from crawler.http import Wire
    w = Wire()
    for kind, data in ((0, b"* text"), (1, b"HTTP/1.1 200 OK\r\n"), (2, b"GET / HTTP/1.1\r\n"), (3, b"x" * 100), (5, b"y" * 50)):
        w(kind, data)
    assert w.n == 17 + 16 + 100 + 50


def test_changed_card_defers_content_to_the_detail_page(ctx):
    url = "https://r/jobs/x/30"
    ctx.fetcher.responses[url] = ok(url, DESC)
    assert fetch_detail(ctx, card(30), url, parse_ok) == "stored"
    later = NOW + timedelta(hours=2)
    ctx.now = later
    due = reconcile_cards(ctx, [card(30, title="Senior Nurse 30", location="Leeds")])
    assert [r for _, r in due] == ["list fields changed"]
    row = ctx.store.get("reed:30")
    assert row["title"] == "Nurse 30" and row["location"] == "Leeds, West Yorkshire" and row["last_seen_at"] == later
    assert reconcile_cards(ctx, [card(30, title="Senior Nurse 30", location="Leeds")])[0][1] == "list fields changed"


def test_recheck_halts_after_a_run_of_blocks(ctx):
    for i in range(40, 60):
        u = f"https://r/jobs/x/{i}"
        ctx.fetcher.responses[u] = ok(u, DESC)
        assert fetch_detail(ctx, card(i), u, parse_ok) == "stored"
        ctx.fetcher.responses[u] = Response(u, 403, "", 0, 1, "blocked", "http_403")
    with ctx.store.conn.cursor() as cur:
        cur.execute("UPDATE jobs SET last_seen_at = %s", (NOW - timedelta(days=5),))
    ctx.store.conn.commit()
    ctx.workers = 1
    recheck_stale(ctx, lambda c: c["url"], lambda c: parse_ok)
    assert len(ctx.fetcher.calls) == 20 + 8
    with ctx.store.conn.cursor() as cur:
        cur.execute("SELECT count(*) AS n FROM jobs WHERE removed_at IS NOT NULL")
        assert cur.fetchone()["n"] == 0


def test_reed_rechecks_before_spending_on_searches(ctx, monkeypatch):
    from crawler.sources import reed as R
    order = []
    monkeypatch.setattr(R, "recheck_stale", lambda *a, **k: order.append("recheck"))
    monkeypatch.setattr(R, "_load_sitemap_queries", lambda c: [])
    monkeypatch.setattr(R, "UK_TOWNS", ["Leeds"])
    monkeypatch.setattr(R, "paginate", lambda *a, **k: order.append("search") or [])
    R.crawl(ctx)
    assert order == ["recheck", "search"]


def test_reed_api_falls_back_to_the_page_and_only_removes_on_a_real_not_found(ctx):
    import json as _json

    from crawler.parse import reed as RP
    from crawler.sources import reed as R
    from tests.test_parsers import REED_API
    page = "https://www.reed.co.uk/jobs/support-worker/1"
    c = {"source": "reed", "source_job_id": "1", "url": page, "title": "Support Worker"}
    body = _json.loads(_json.dumps(REED_API)); body["result"]["jobDetails"]["id"] = 1
    ctx.fetcher.responses = {RP.api_url("1"): ok(RP.api_url("1"), _json.dumps(body))}
    assert R.fetch_job(ctx, c) == "stored" and ctx.fetcher.calls == [RP.api_url("1")]
    ctx.fetcher.calls.clear()
    ctx.fetcher.responses = {RP.api_url("1"): Response(RP.api_url("1"), 404, '{"message":"no Route matched"}', 0, 1, "not_found")}
    assert R.fetch_job(ctx, c) == "removed"
    assert ctx.fetcher.calls == [RP.api_url("1"), page]
    assert ctx.store.get("reed:1")["removed_at"] is not None
    ctx.store.observe(ctx.run_id, {**c, "description": "x"}, NOW, full=True)
    ctx.fetcher.responses = {RP.api_url("1"): Response(RP.api_url("1"), 404, '{"message":"no Route matched"}', 0, 1, "not_found"),
                             page: ok(page, "<html><body>nothing parseable here at all</body></html>" * 10)}
    assert R.fetch_job(ctx, c) == "unknown"
    assert ctx.store.get("reed:1")["removed_at"] is None
    ctx.fetcher.responses = {RP.api_url("1"): Response(RP.api_url("1"), 404, '"Job not found for Id: 1"', 0, 1, "not_found")}
    assert R.fetch_job(ctx, c) == "removed" and ctx.store.get("reed:1")["removed_at"] is not None


def test_transport_error_on_a_sticky_session_retries_on_a_new_ip(monkeypatch):
    import crawler.http as H
    from crawler.config import Proxy
    monkeypatch.setenv("STICKY_REQUESTS_REED", "20")
    monkeypatch.setattr(H.time, "sleep", lambda s: None)
    tags = []

    class Resp:
        status_code, url, text, content = 200, "u", "<html>" + "x" * 500 + "</html>", b""
        headers = {"content-length": "500"}

    class Sess:
        curl_options: dict = {}

        def __init__(self, n):
            self.n = n

        def request(self, method, url, proxies=None, **kw):
            tags.append(proxies["https"].split("-sessid-")[1].split("@")[0].split(":")[0])
            if self.n == 0:
                raise Exception("Failed to perform, curl: (7) CONNECT tunnel failed, response 502")
            return Resp()

        def close(self):
            pass

    made = []
    monkeypatch.setattr(H, "new_session", lambda profile: made.append(1) or Sess(len(made) - 1))
    f = H.Fetcher(source="reed", proxy=Proxy("http", "p.example", 7777, "u", "pw"), settings=settings(), store=None,
                  run_id=0, budget=Budget(10**9, 60))
    f._log = lambda rec: None
    r = f.get("https://www.reed.co.uk/jobs/x/1")
    assert r.ok and len(made) == 2 and len(tags) == 2 and tags[0] != tags[1]


def test_breaker_pauses_a_refused_board_and_backs_off(monkeypatch):
    import crawler.http as H
    clock = [1000.0]
    monkeypatch.setattr(H.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(H.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s))
    b = H.Breaker(window=10, threshold=0.5, pause_s=90)
    assert [b.record(i % 2 == 0) for i in range(9)] == [0.0] * 9
    assert b.record(False) == 90
    b.wait(threading.Event(), Budget(10**9, 10**9))
    assert clock[0] >= 1090
    assert [b.record(True) for _ in range(10)][-1] == 180
    for _ in range(10):
        b.record(False)
    assert b.pause == 90


def test_first_sweep_stops_after_a_run_of_pages_with_nothing_new(ctx):
    for i in range(10, 20):
        u = f"https://r/jobs/x/{i}"
        ctx.fetcher.responses[u] = ok(u, DESC)
        assert fetch_detail(ctx, card(i), u, parse_ok) == "stored"
    known = iter(range(10, 20))
    pages = {f"p{p}": [card(500 + p)] if p in (0, 3) else [card(next(known))] for p in range(8)}
    pages.update({f"p{p}": [card(500 + p)] for p in range(8, 30)})
    ctx.fetcher.responses.update({f"list?p={p}": ok(f"list?p={p}", f"p{p}") for p in range(30)})
    due = paginate(ctx, lambda p: f"list?p={p}", lambda html: pages.get(html, []), max_pages=30, parallel=1, stop_after_empty=3)
    assert [c["source_job_id"] for c, r in due if r == "new"] == ["500", "503"]
    assert ctx.stats["list_pages"] == 7
