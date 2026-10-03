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
