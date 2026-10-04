"""Store behaviour against the test database (skipped when no Postgres is reachable)."""
import threading
from datetime import datetime, timedelta, timezone

import psycopg
import pytest

from crawler.config import settings
from crawler.db import LockedStore, Store
from crawler.lifecycle import test_dsn as resolve_test_dsn

DSN = resolve_test_dsn(settings().database_url)
NOW = datetime(2026, 10, 3, 12, 0, tzinfo=timezone.utc)


def _available() -> bool:
    try:
        psycopg.connect(DSN, connect_timeout=2).close()
        return True
    except Exception:
        return False


pytestmark = pytest.mark.skipif(not _available(), reason="test database not reachable")


@pytest.fixture
def store():
    s = Store(DSN)
    s.reset_for_tests()
    yield s
    s.close()


def job(i, **kw):
    return {"source": "reed", "source_job_id": str(i), "url": f"https://www.reed.co.uk/jobs/x/{i}",
            "title": "Nurse", "company": "Trust", "location": "Leeds", "description": "Band 5 nurse wanted.", **kw}


def test_observe_lifecycle(store):
    run = store.begin_run(NOW)
    assert store.observe(run, job(1), NOW, full=True) == "new"
    assert store.observe(run, job(1), NOW, full=True) == "seen"
    assert store.observe(run, job(1, title="Senior Nurse"), NOW + timedelta(hours=1), full=False) == "changed"
    row = store.get("reed:1")
    assert row["title"] == "Senior Nurse" and row["first_seen_at"] == NOW
    assert store.mark_removed(run, "reed:1", NOW + timedelta(days=1), "410") is True
    assert store.mark_removed(run, "reed:1", NOW + timedelta(days=1), "410") is False
    assert store.observe(run, job(1, title="Senior Nurse"), NOW + timedelta(days=2), full=True) == "reappeared"
    row = store.get("reed:1")
    assert row["removed_at"] is None and row["first_seen_at"] == NOW
    counts = store.run_counts(run)
    assert (counts["jobs_new"], counts["jobs_changed"], counts["jobs_removed"], counts["jobs_reappeared"]) == (1, 1, 1, 1)


def test_removal_requires_evidence(store):
    run = store.begin_run(NOW)
    store.observe(run, job(2), NOW, full=True)
    with pytest.raises(ValueError):
        store.mark_removed(run, "reed:2", NOW, "")


def test_query_scheduler_backs_off_unproductive_queries(store):
    qs = ["a", "b", "c"]
    assert store.order_queries("reed", qs) == qs
    store.mark_query("reed", "a", NOW, new=0)
    store.mark_query("reed", "b", NOW, new=5)
    assert store.order_queries("reed", qs) == ["c", "b", "a"]
    assert store.has_run("reed", "a") and not store.has_run("reed", "c")
    store.mark_query("reed", "a", NOW + timedelta(hours=1), new=0)
    with store.conn.cursor() as cur:
        cur.execute("SELECT zero_streak, runs FROM query_state WHERE source='reed' AND query='a'")
        assert tuple(cur.fetchone().values()) == (2, 2)


def test_locked_store_serialises_threads(store):
    locked = LockedStore(store)
    run = locked.begin_run(NOW)
    errors = []

    def work(i):
        try:
            for j in range(5):
                locked.observe(run, job(100 + i * 10 + j), NOW, full=True)
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=work, args=(i,)) for i in range(6)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert not errors
    assert locked.run_counts(run)["jobs_new"] == 30


def test_run_counts_separate_blocked_attempts_from_failed_urls(store):
    run = store.begin_run(NOW)
    rec = {"run_id": run, "ts": NOW, "source": "linkedin", "kind": "detail", "status": 429, "bytes": 1000,
           "latency_ms": 5, "block_reason": "http_429", "error": None, "session_tag": "chrome:a"}
    store.log_request({**rec, "url": "u1", "attempt": 1, "outcome": "blocked"})
    store.log_request({**rec, "url": "u1", "attempt": 2, "outcome": "ok", "status": 200, "block_reason": None})
    store.log_request({**rec, "url": "u2", "attempt": 1, "outcome": "blocked"})
    store.log_request({**rec, "url": "u2", "attempt": 2, "outcome": "blocked"})
    counts = store.run_counts(run)
    assert (counts["requests_total"], counts["requests_blocked"], counts["requests_failed"]) == (4, 3, 1)


def test_auto_shares_follow_measured_yield_with_floor():
    from crawler.main import auto_shares
    shares = auto_shares({"linkedin": (1000, 10_000_000), "indeed": (500, 10_000_000), "reed": (100, 10_000_000)},
                         ["linkedin", "indeed", "reed"], 0.10)
    assert round(sum(shares.values()), 3) == 1.0
    assert shares["linkedin"] > shares["indeed"] > shares["reed"] >= 0.10
    assert auto_shares({}, ["a", "b"], 0.10) == {"a": 0.5, "b": 0.5}


def test_source_yields_from_requests_and_events(store):
    run = store.begin_run(NOW)
    store.observe(run, job(7), NOW, full=True)
    store.log_request({"run_id": run, "ts": NOW, "source": "reed", "kind": "detail", "url": "u", "attempt": 1,
                       "session_tag": "chrome", "status": 200, "bytes": 5000, "latency_ms": 1, "outcome": "ok",
                       "block_reason": None, "error": None})
    assert store.source_yields(run) == {"reed": (1, 5000)}


def test_run_budget_scales_with_last_yield_within_floor_and_ceiling():
    from crawler.main import run_budget_mb
    assert run_budget_mb(85, {}, 40000, 0.4) == 85
    assert run_budget_mb(85, {"a": (4000, 100_000_000)}, 40000, 0.4) == 85
    assert run_budget_mb(85, {"a": (2000, 100_000_000)}, 40000, 0.4) == 42.5
    assert run_budget_mb(85, {"a": (100, 100_000_000)}, 40000, 0.4) == 34.0
    assert run_budget_mb(85, {"a": (9000, 100_000_000)}, 0, 0.4) == 85


def test_paced_budget_spreads_what_is_left_over_the_runs_left():
    from crawler.main import paced_budget_mb
    deadline = NOW + timedelta(hours=10)
    assert paced_budget_mb(10.0, 4.0, deadline, NOW, 3600) == 600.0
    assert paced_budget_mb(10.0, 4.0, deadline, NOW + timedelta(hours=9, minutes=30), 3600) == 6000.0
    assert paced_budget_mb(10.0, 10.5, deadline, NOW, 3600) == 0.0
    assert paced_budget_mb(10.0, 9.0, NOW - timedelta(hours=1), NOW, 3600) == 1000.0


def test_first_run_shares_follow_measured_priors():
    from crawler.main import PRIOR_YIELDS, auto_shares
    shares = auto_shares(PRIOR_YIELDS, ["reed", "linkedin", "indeed"], 0.10)
    assert shares["reed"] > shares["linkedin"] > shares["indeed"] >= 0.10


def test_proven_queries_are_revisited_before_the_untried_long_tail(store):
    qs = ["hot", "cold", "fresh", "recent_hot"]
    store.mark_query("indeed", "hot", NOW - timedelta(hours=5), new=9)
    store.mark_query("indeed", "cold", NOW - timedelta(hours=5), new=1)
    store.mark_query("indeed", "recent_hot", NOW - timedelta(minutes=30), new=12)
    assert store.order_queries("indeed", qs)[0] == "fresh"
    assert store.order_queries("indeed", qs, now=NOW, revisit_hours=2) == ["hot", "fresh", "cold", "recent_hot"]
    store.mark_query("indeed", "warm", NOW - timedelta(hours=5), new=5)
    assert store.order_queries("indeed", qs + ["warm", "fresh2"], now=NOW, revisit_hours=2)[:4] == ["hot", "fresh", "warm", "fresh2"]
