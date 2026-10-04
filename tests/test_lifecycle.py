"""Fixture runner in Rotto's format: committed fixtures pass and the checker catches what it should."""
import copy
import glob
import json

import psycopg
import pytest

from crawler.config import settings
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
PUBLIC = "tests/fixtures/lifecycle.json"


@pytest.mark.parametrize("path", sorted(glob.glob("tests/fixtures/*.json")))
def test_committed_fixtures_pass(path):
    assert run_fixture(path, DSN, verbose=False) == 0


def _variant(tmp_path, change):
    fx = copy.deepcopy(json.load(open(PUBLIC)))
    change(fx["runs"])
    p = tmp_path / "variant.json"
    p.write_text(json.dumps(fx))
    return run_fixture(str(p), DSN, verbose=False)


def test_checker_catches_wrong_counts_rows_and_hashes(tmp_path):
    assert _variant(tmp_path, lambda r: r[1]["expected"]["report"].update(jobs_new=2)) == 1
    assert _variant(tmp_path, lambda r: r[0]["expected"]["rows"].pop("reed:102")) == 1
    assert _variant(tmp_path, lambda r: r[2]["expected"]["rows"]["reed:101"].update(content_hash_equals_run="initial")) == 1
    assert _variant(tmp_path, lambda r: r[1]["expected"]["rows"]["reed:103"].update(content_hash_equals_run="initial")) == 1
    assert _variant(tmp_path, lambda r: r[0]["expected"]["rows"].update({"reed:999": {}})) == 1
