"""Fixture runner edge cases a private fixture could contain (skipped when no Postgres is reachable)."""
import json

import psycopg
import pytest

from crawler.config import settings
from crawler.db import Store
from crawler.lifecycle import run_fixture
from crawler.lifecycle import test_dsn as resolve_test_dsn

DSN = resolve_test_dsn(settings().database_url)


def _available() -> bool:
    try:
        psycopg.connect(DSN, connect_timeout=2).close()
        return True
    except Exception:
        return False


pytestmark = pytest.mark.skipif(not _available(), reason="test database not reachable")

JOB = {"source": "reed", "source_job_id": "1", "url": "https://www.reed.co.uk/jobs/nurse/1", "title": "Nurse",
       "company": "Trust", "location": "Leeds", "salary_min": 30000, "salary_max": 35000, "salary_period": "year",
       "description": "Band 5 nurse."}


def run(tmp_path, runs):
    p = tmp_path / "f.json"
    p.write_text(json.dumps({"runs": runs}))
    return run_fixture(str(p), DSN, verbose=False)


def row():
    s = Store(DSN)
    try:
        return s.get("reed:1")
    finally:
        s.close()


def test_bare_id_sighting_keeps_fields(tmp_path):
    assert run(tmp_path, [
        {"now": "2026-10-01T08:00:00Z", "observed": [JOB]},
        {"now": "2026-10-02T08:00:00Z", "observed": [{"id": "reed:1"}],
         "expect": {"report": {"jobs_new": 0, "jobs_changed": 0},
                    "jobs": [{"id": "reed:1", "title": "Nurse", "url": JOB["url"], "last_seen_at": "$now"}]}},
    ]) == 0


def test_list_only_salary_edit_counts_as_changed(tmp_path):
    edit = {k: v for k, v in JOB.items() if k != "description"} | {"salary_max": 38000}
    assert run(tmp_path, [
        {"now": "2026-10-01T08:00:00Z", "observed": [JOB]},
        {"now": "2026-10-02T08:00:00Z", "observed": [edit],
         "expect": {"report": {"jobs_changed": 1}, "jobs": [{"id": "reed:1", "salary_max": 38000, "description": "Band 5 nurse."}]}},
    ]) == 0


def test_fetch_results_in_observations(tmp_path):
    assert run(tmp_path, [
        {"now": "2026-10-01T08:00:00Z", "observed": [JOB]},
        {"now": "2026-10-02T08:00:00Z", "observed": [{"id": "reed:1", "status": 403}],
         "expect": {"report": {"jobs_removed": 0, "jobs_changed": 0}, "jobs": [{"id": "reed:1", "removed_at": None}]}},
        {"now": "2026-10-03T08:00:00Z", "observed": [{"id": "reed:1", "status": 410}],
         "expect": {"report": {"jobs_removed": 1}, "jobs": [{"id": "reed:1", "removed_at": "$now"}], "live_jobs": 0}},
        {"now": "2026-10-04T08:00:00Z", "removed": ["reed:1"], "expect": {"report": {"jobs_removed": 0}}},
        {"now": "2026-10-05T08:00:00Z", "interrupted": True, "observed": [JOB],
         "expect": {"report": {"jobs_new": 0}, "jobs": [{"id": "reed:1", "removed_at": None,
                                                         "first_seen_at": "2026-10-01T08:00:00Z"}]}},
    ]) == 0
    assert row()["title"] == "Nurse"
