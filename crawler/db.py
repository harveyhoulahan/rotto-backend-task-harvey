"""Schema, reconciliation and lifecycle. The live crawler and `make test` both write through Store."""
from __future__ import annotations

import hashlib
import json
import re
import threading
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id               text PRIMARY KEY,
    source           text NOT NULL,
    source_job_id    text NOT NULL,
    url              text NOT NULL,
    title            text NOT NULL,
    company          text,
    company_logo_url text,
    location         text,
    work_type        text,
    salary_min       numeric,
    salary_max       numeric,
    salary_period    text,
    posted_at        timestamptz,
    description      text,
    canonical_job_id text,
    content_hash     text,
    first_seen_at    timestamptz NOT NULL,
    last_seen_at     timestamptz NOT NULL,
    removed_at       timestamptz,
    detail_fetched_at timestamptz,
    list_hash        text,
    simhash          bigint,
    removal_evidence text,
    embedding         real[],
    UNIQUE (source, source_job_id)
);
ALTER TABLE jobs ADD COLUMN IF NOT EXISTS embedding real[];
CREATE INDEX IF NOT EXISTS jobs_source_live_idx ON jobs (source) WHERE removed_at IS NULL;
CREATE INDEX IF NOT EXISTS jobs_canonical_idx ON jobs (canonical_job_id);
CREATE INDEX IF NOT EXISTS jobs_last_seen_idx ON jobs (source, last_seen_at);

CREATE TABLE IF NOT EXISTS crawl_runs (
    id          bigserial PRIMARY KEY,
    started_at  timestamptz NOT NULL,
    finished_at timestamptz,
    status      text NOT NULL DEFAULT 'running',
    report      jsonb
);

CREATE TABLE IF NOT EXISTS requests (
    id           bigserial PRIMARY KEY,
    run_id       bigint,
    ts           timestamptz NOT NULL,
    source       text,
    kind         text,
    url          text NOT NULL,
    attempt      int,
    session_tag  text,
    status       int,
    bytes        bigint,
    latency_ms   int,
    outcome      text,
    block_reason text,
    error        text
);
CREATE INDEX IF NOT EXISTS requests_run_idx ON requests (run_id);

CREATE TABLE IF NOT EXISTS query_state (
    source      text NOT NULL,
    query       text NOT NULL,
    last_run_at timestamptz,
    last_new    int,
    runs        int NOT NULL DEFAULT 0,
    zero_streak int NOT NULL DEFAULT 0,
    PRIMARY KEY (source, query)
);
ALTER TABLE query_state ADD COLUMN IF NOT EXISTS zero_streak int NOT NULL DEFAULT 0;

CREATE TABLE IF NOT EXISTS dedupe_links (
    a         text NOT NULL,
    b         text NOT NULL,
    sim       real,
    title_sim real,
    rule      text,
    run_id    bigint,
    ts        timestamptz NOT NULL,
    PRIMARY KEY (a, b)
);

CREATE TABLE IF NOT EXISTS job_events (
    id      bigserial PRIMARY KEY,
    run_id  bigint,
    job_id  text NOT NULL,
    ts      timestamptz NOT NULL,
    event   text NOT NULL,
    detail  jsonb
);
CREATE INDEX IF NOT EXISTS job_events_run_idx ON job_events (run_id, event);
"""

EXPORT_FIELDS = [
    "id", "source", "source_job_id", "url", "title", "company", "company_logo_url", "location",
    "work_type", "salary_min", "salary_max", "salary_period", "posted_at", "description",
    "canonical_job_id", "content_hash", "first_seen_at", "last_seen_at", "removed_at",
]
CONTENT_FIELDS = ["title", "company", "company_logo_url", "location", "work_type",
                  "salary_min", "salary_max", "salary_period", "posted_at", "description"]
LIST_FIELDS = ["title", "company", "location", "posted_at"]
_WS = re.compile(r"\s+")


def _norm_value(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, datetime):
        return v.astimezone(UTC).strftime("%Y-%m-%d")
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    return _WS.sub(" ", str(v)).strip().lower()


def content_hash(job: dict) -> str:
    payload = "\x1f".join(_norm_value(job.get(k)) for k in CONTENT_FIELDS)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def list_hash(job: dict) -> str:
    payload = "\x1f".join(_norm_value(job.get(k)) for k in LIST_FIELDS)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def job_id(source: str, source_job_id: str) -> str:
    return f"{source}:{source_job_id}"


class Store:
    def __init__(self, dsn: str):
        self.dsn = dsn
        self.conn = psycopg.connect(dsn, row_factory=dict_row, autocommit=False)

    def migrate(self) -> None:
        with self.conn.cursor() as cur:
            cur.execute(SCHEMA)
        self.conn.commit()

    def reset_for_tests(self) -> None:
        with self.conn.cursor() as cur:
            cur.execute("DROP TABLE IF EXISTS job_events, requests, crawl_runs, query_state, dedupe_links, jobs "
                        "CASCADE")
        self.conn.commit()
        self.migrate()

    def begin_run(self, now: datetime) -> int:
        with self.conn.cursor() as cur:
            cur.execute("INSERT INTO crawl_runs (started_at) VALUES (%s) RETURNING id", (now,))
            run_id = cur.fetchone()["id"]
        self.conn.commit()
        return run_id

    def finish_run(self, run_id: int, now: datetime, status: str, report: dict) -> None:
        with self.conn.cursor() as cur:
            cur.execute("UPDATE crawl_runs SET finished_at=%s, status=%s, report=%s WHERE id=%s",
                        (now, status, Jsonb(report), run_id))
        self.conn.commit()

    def close_interrupted_runs(self, now: datetime) -> int:
        with self.conn.cursor() as cur:
            cur.execute("UPDATE crawl_runs SET finished_at=%s, status='interrupted' WHERE finished_at IS NULL", (now,))
            n = cur.rowcount
        self.conn.commit()
        return n

    def log_request(self, rec: dict) -> None:
        with self.conn.cursor() as cur:
            cur.execute(
                """INSERT INTO requests (run_id, ts, source, kind, url, attempt, session_tag, status,
                                         bytes, latency_ms, outcome, block_reason, error)
                   VALUES (%(run_id)s, %(ts)s, %(source)s, %(kind)s, %(url)s, %(attempt)s, %(session_tag)s,
                           %(status)s, %(bytes)s, %(latency_ms)s, %(outcome)s, %(block_reason)s, %(error)s)""",
                rec)
        self.conn.commit()

    def get(self, jid: str) -> dict | None:
        with self.conn.cursor() as cur:
            cur.execute("SELECT * FROM jobs WHERE id=%s", (jid,))
            return cur.fetchone()

    def states(self, source: str, source_ids: Iterable[str]) -> dict[str, dict]:
        ids = [job_id(source, s) for s in source_ids]
        if not ids:
            return {}
        with self.conn.cursor() as cur:
            cur.execute("""SELECT id, list_hash, content_hash, detail_fetched_at, removed_at, last_seen_at
                           FROM jobs WHERE id = ANY(%s)""", (ids,))
            return {r["id"]: r for r in cur.fetchall()}

    def stale_candidates(self, source: str, before: datetime, limit: int) -> list[dict]:
        with self.conn.cursor() as cur:
            cur.execute("""SELECT id, source_job_id, url FROM jobs
                           WHERE source=%s AND removed_at IS NULL AND last_seen_at < %s
                           ORDER BY last_seen_at ASC LIMIT %s""", (source, before, limit))
            return cur.fetchall()

    def iter_export(self):
        with self.conn.cursor(name="export_cur") as cur:
            cur.itersize = 2000
            cur.execute(f"SELECT {', '.join(EXPORT_FIELDS)} FROM jobs ORDER BY id")
            yield from cur

    def live_for_dedupe(self) -> list[dict]:
        with self.conn.cursor() as cur:
            cur.execute("""SELECT id, source, title, company, location, description, simhash, embedding,
                                  salary_min, salary_max, salary_period, canonical_job_id, first_seen_at
                           FROM jobs WHERE removed_at IS NULL""")
            return cur.fetchall()

    def rows_needing_embedding(self, limit: int) -> list[dict]:
        with self.conn.cursor() as cur:
            cur.execute("""SELECT id, title, company, location, description FROM jobs
                           WHERE embedding IS NULL AND description IS NOT NULL AND removed_at IS NULL
                           LIMIT %s""", (limit,))
            return cur.fetchall()

    def set_embeddings(self, pairs: list[tuple[list[float], str]]) -> None:
        with self.conn.cursor() as cur:
            cur.executemany("UPDATE jobs SET embedding=%s WHERE id=%s", pairs)
        self.conn.commit()

    def order_queries(self, source: str, queries: list[str], *, now: datetime | None = None,
                      revisit_hours: float | None = None, hot_min_new: int = 3) -> list[str]:
        """Never-crawled first, then by due time: last run plus a backoff growing with consecutive runs that
        found nothing new (6h per run, capped at 3 days). Ties keep the given order.
        With revisit_hours, proven queries (at least hot_min_new new jobs last time, last run more than
        revisit_hours ago, most productive first) alternate with the usual order: on page-1-only boards a revisit
        is the only way to see a busy search's newest jobs, and untried searches still find new ones."""
        with self.conn.cursor() as cur:
            cur.execute("SELECT query, last_run_at, last_new, zero_streak FROM query_state WHERE source=%s", (source,))
            seen = {r["query"]: r for r in cur.fetchall()}
        epoch = datetime.min.replace(tzinfo=UTC)
        pos = {q: i for i, q in enumerate(queries)}

        def due(q):
            r = seen.get(q)
            if not r or not r["last_run_at"]:
                return epoch, pos[q]
            return r["last_run_at"] + timedelta(hours=min(6 * r["zero_streak"], 72)), pos[q]
        ordered = sorted(queries, key=due)
        if revisit_hours is None or now is None:
            return ordered
        cutoff = now - timedelta(hours=revisit_hours)
        hot = [q for q in queries if (r := seen.get(q)) and r["last_run_at"] and r["last_run_at"] <= cutoff
               and (r["last_new"] or 0) >= hot_min_new]
        hot.sort(key=lambda q: (-(seen[q]["last_new"] or 0), pos[q]))
        hot_set = set(hot)
        rest = [q for q in ordered if q not in hot_set]
        mixed = [q for pair in zip(hot, rest, strict=False) for q in pair]
        n = min(len(hot), len(rest))
        return mixed + hot[n:] + rest[n:]

    def has_run(self, source: str, query: str) -> bool:
        with self.conn.cursor() as cur:
            cur.execute("SELECT 1 FROM query_state WHERE source=%s AND query=%s AND runs > 0", (source, query))
            return cur.fetchone() is not None

    def mark_query(self, source: str, query: str, now: datetime, new: int) -> None:
        with self.conn.cursor() as cur:
            cur.execute("""INSERT INTO query_state (source, query, last_run_at, last_new, runs, zero_streak)
                           VALUES (%s,%s,%s,%s,1,%s)
                           ON CONFLICT (source, query) DO UPDATE SET last_run_at=EXCLUDED.last_run_at,
                               last_new=EXCLUDED.last_new, runs=query_state.runs+1,
                               zero_streak=CASE WHEN EXCLUDED.last_new > 0 THEN 0 ELSE query_state.zero_streak+1 END""",
                        (source, query, now, new, 0 if new > 0 else 1))
        self.conn.commit()

    def touched_ids(self, run_id: int) -> set[str]:
        with self.conn.cursor() as cur:
            cur.execute("SELECT DISTINCT job_id FROM job_events "
                        "WHERE run_id=%s AND event IN ('new','changed','reappeared')", (run_id,))
            return {r["job_id"] for r in cur.fetchall()}

    def observe(self, run_id: int, job: dict, now: datetime, *, full: bool) -> str:
        """Reconcile one sighting; full=True when the detail page was parsed. Returns new|changed|seen|reappeared."""
        jid = job_id(job["source"], str(job["source_job_id"]))
        job = dict(job, id=jid, source_job_id=str(job["source_job_id"]))
        existing = self.get(jid)
        with self.conn.cursor() as cur:
            if existing is None:
                ch = content_hash(job)
                cur.execute(
                    """INSERT INTO jobs (id, source, source_job_id, url, title, company, company_logo_url,
                           location, work_type, salary_min, salary_max, salary_period, posted_at, description,
                           canonical_job_id, content_hash, first_seen_at, last_seen_at, removed_at,
                           detail_fetched_at, list_hash, simhash)
                       VALUES (%(id)s, %(source)s, %(source_job_id)s, %(url)s, %(title)s, %(company)s,
                           %(company_logo_url)s, %(location)s, %(work_type)s, %(salary_min)s, %(salary_max)s,
                           %(salary_period)s, %(posted_at)s, %(description)s, %(id)s, %(content_hash)s,
                           %(now)s, %(now)s, NULL, %(detail_fetched_at)s, %(list_hash)s, %(simhash)s)""",
                    {**{k: job.get(k) for k in CONTENT_FIELDS}, "id": jid, "source": job["source"],
                     "source_job_id": job["source_job_id"], "url": job["url"], "content_hash": ch,
                     "now": now, "detail_fetched_at": now if full else None,
                     "list_hash": job.get("list_hash") or list_hash(job),
                     "simhash": job.get("simhash")})
                event = "new"
                self._event(cur, run_id, jid, now, event, None)
                self.conn.commit()
                return event

            merged = dict(existing)
            card_hash = job.get("list_hash") or list_hash(job)
            if full:
                fields = CONTENT_FIELDS
            elif existing["list_hash"] in (None, card_hash):
                fields = []
            else:
                fields = LIST_FIELDS
            changed_fields = []
            for k in fields:
                if k in job and _norm_value(job[k]) != _norm_value(existing.get(k)):
                    merged[k] = job[k]
                    changed_fields.append(k)
            if "url" in job and job["url"] and job["url"] != existing["url"]:
                merged["url"] = job["url"]
            new_hash = content_hash(merged)
            content_changed = new_hash != existing["content_hash"]
            reappeared = existing["removed_at"] is not None

            cur.execute(
                """UPDATE jobs SET url=%(url)s, title=%(title)s, company=%(company)s,
                       company_logo_url=%(company_logo_url)s, location=%(location)s, work_type=%(work_type)s,
                       salary_min=%(salary_min)s, salary_max=%(salary_max)s, salary_period=%(salary_period)s,
                       posted_at=%(posted_at)s, description=%(description)s, content_hash=%(content_hash)s,
                       last_seen_at=%(now)s, removed_at=NULL, removal_evidence=NULL,
                       detail_fetched_at=COALESCE(%(detail_fetched_at)s, detail_fetched_at),
                       list_hash=%(list_hash)s, simhash=COALESCE(%(simhash)s, simhash),
                       embedding=CASE WHEN %(reembed)s THEN NULL ELSE embedding END
                   WHERE id=%(id)s""",
                {**{k: merged.get(k) for k in CONTENT_FIELDS}, "id": jid, "url": merged["url"],
                 "content_hash": new_hash, "now": now, "detail_fetched_at": now if full else None,
                 "list_hash": card_hash if (full or fields) else existing["list_hash"] or card_hash,
                 "simhash": job.get("simhash"), "reappeared": reappeared,
                 "reembed": content_changed})
            if reappeared:
                event = "reappeared"
                self._event(cur, run_id, jid, now, event, {"changed": changed_fields})
                if content_changed:
                    self._event(cur, run_id, jid, now, "changed", {"fields": changed_fields})
            elif content_changed:
                event = "changed"
                self._event(cur, run_id, jid, now, event, {"fields": changed_fields})
            else:
                event = "seen"
            self.conn.commit()
            return event

    def source_yields(self, run_id: int) -> dict[str, tuple[int, int]]:
        """{source: (new jobs, bytes)} for one run."""
        with self.conn.cursor() as cur:
            cur.execute("""SELECT r.source, COALESCE(SUM(r.bytes), 0) AS bytes,
                                  (SELECT COUNT(*) FROM job_events e JOIN jobs j ON j.id = e.job_id
                                   WHERE e.run_id = r.run_id AND e.event = 'new' AND j.source = r.source) AS new
                           FROM requests r WHERE r.run_id = %s GROUP BY r.source, r.run_id""", (run_id,))
            return {row["source"]: (int(row["new"]), int(row["bytes"])) for row in cur.fetchall()}

    def total_bytes(self) -> int:
        with self.conn.cursor() as cur:
            cur.execute("SELECT COALESCE(SUM(bytes), 0) AS n FROM requests")
            return int(cur.fetchone()["n"])

    def last_finished_run(self) -> int | None:
        with self.conn.cursor() as cur:
            cur.execute("""SELECT id FROM crawl_runs WHERE finished_at IS NOT NULL
                           AND status NOT IN ('audit', 'relink', 'no_proxy', 'interrupted')
                           AND EXISTS (SELECT 1 FROM requests WHERE run_id = crawl_runs.id)
                           ORDER BY id DESC LIMIT 1""")
            row = cur.fetchone()
            return row["id"] if row else None

    def sight(self, run_id: int, jid: str, now: datetime) -> str | None:
        """The listing was seen live without its content being read: advance last_seen_at, and if it had been
        removed it has reappeared (removed_at cleared, first_seen_at kept). -> seen | reappeared | None (unknown id)"""
        with self.conn.cursor() as cur:
            cur.execute("SELECT removed_at FROM jobs WHERE id=%s FOR UPDATE", (jid,))
            row = cur.fetchone()
            if row is None:
                self.conn.commit()
                return None
            cur.execute("UPDATE jobs SET last_seen_at=%s, removed_at=NULL, removal_evidence=NULL WHERE id=%s",
                        (now, jid))
            event = "reappeared" if row["removed_at"] is not None else "seen"
            if event == "reappeared":
                self._event(cur, run_id, jid, now, event, None)
        self.conn.commit()
        return event

    def mark_removed(self, run_id: int, jid: str, now: datetime, evidence: str) -> bool:
        if not evidence:
            raise ValueError("removal needs evidence")
        with self.conn.cursor() as cur:
            cur.execute("""UPDATE jobs SET removed_at=%s, removal_evidence=%s
                           WHERE id=%s AND removed_at IS NULL""", (now, evidence, jid))
            removed = cur.rowcount == 1
            if removed:
                self._event(cur, run_id, jid, now, "removed", {"evidence": evidence})
        self.conn.commit()
        return removed

    def save_links(self, links: list[dict], run_id: int, now: datetime) -> None:
        if not links:
            return
        with self.conn.cursor() as cur:
            cur.executemany(
                """INSERT INTO dedupe_links (a, b, sim, title_sim, rule, run_id, ts) VALUES (%s,%s,%s,%s,%s,%s,%s)
                   ON CONFLICT (a, b) DO UPDATE SET sim=EXCLUDED.sim, title_sim=EXCLUDED.title_sim, rule=EXCLUDED.rule,
                       run_id=EXCLUDED.run_id, ts=EXCLUDED.ts""",
                [(min(k["a"], k["b"]), max(k["a"], k["b"]), k["sim"], k["title_sim"], k["rule"], run_id, now)
                 for k in links])
        self.conn.commit()

    def iter_links(self):
        with self.conn.cursor() as cur:
            cur.execute("""SELECT l.a, l.b, l.sim, l.title_sim, l.rule, ja.canonical_job_id,
                                  ja.title AS title_a, ja.company AS company_a, ja.location AS location_a,
                                  jb.title AS title_b, jb.company AS company_b, jb.location AS location_b
                           FROM dedupe_links l JOIN jobs ja ON ja.id=l.a JOIN jobs jb ON jb.id=l.b
                           WHERE ja.canonical_job_id = jb.canonical_job_id ORDER BY l.a, l.b""")
            yield from cur

    def set_canonical(self, pairs: list[tuple[str, str]]) -> int:
        if not pairs:
            return 0
        with self.conn.cursor() as cur:
            cur.executemany("UPDATE jobs SET canonical_job_id=%s WHERE id=%s AND canonical_job_id IS DISTINCT FROM %s",
                            [(c, i, c) for c, i in pairs])
            n = cur.rowcount
        self.conn.commit()
        return n

    def _event(self, cur, run_id: int, jid: str, now: datetime, event: str, detail: dict | None) -> None:
        cur.execute("INSERT INTO job_events (run_id, job_id, ts, event, detail) VALUES (%s,%s,%s,%s,%s)",
                    (run_id, jid, now, event, Jsonb(detail) if detail is not None else None))

    def run_counts(self, run_id: int) -> dict:
        with self.conn.cursor() as cur:
            cur.execute("SELECT event, COUNT(DISTINCT job_id) AS n FROM job_events WHERE run_id=%s GROUP BY event",
                        (run_id,))
            ev = {r["event"]: r["n"] for r in cur.fetchall()}
            cur.execute("SELECT source, COUNT(*) AS n FROM jobs WHERE removed_at IS NULL GROUP BY source")
            by_source = {r["source"]: r["n"] for r in cur.fetchall()}
            cur.execute("SELECT COUNT(*) AS n FROM jobs WHERE removed_at IS NULL AND canonical_job_id <> id")
            linked = cur.fetchone()["n"]
            cur.execute("SELECT COUNT(DISTINCT canonical_job_id) AS n FROM jobs WHERE removed_at IS NULL")
            canon = cur.fetchone()["n"]
            cur.execute("""SELECT COUNT(*) AS total,
                                  COUNT(*) FILTER (WHERE outcome='blocked') AS blocked,
                                  COALESCE(SUM(bytes),0) AS bytes
                           FROM requests WHERE run_id=%s""", (run_id,))
            rq = cur.fetchone()
            cur.execute("""SELECT COUNT(*) AS n FROM (
                               SELECT DISTINCT ON (url) outcome FROM requests WHERE run_id=%s
                               ORDER BY url, attempt DESC) last
                           WHERE outcome IN ('blocked', 'error')""", (run_id,))
            failed = cur.fetchone()["n"]
            cur.execute("""SELECT COALESCE(status::text, 'error') AS k, COUNT(*) AS n
                           FROM requests WHERE run_id=%s GROUP BY 1 ORDER BY 1""", (run_id,))
            by_status = {r["k"]: r["n"] for r in cur.fetchall()}
        return {
            "requests_total": rq["total"], "requests_blocked": rq["blocked"], "requests_failed": failed,
            "requests_bytes": int(rq["bytes"]), "requests_by_status": by_status,
            "jobs_by_source": by_source, "duplicates_linked": linked,
            "distinct_canonical_jobs": canon,
            "jobs_new": ev.get("new", 0), "jobs_removed": ev.get("removed", 0),
            "jobs_changed": ev.get("changed", 0), "jobs_reappeared": ev.get("reappeared", 0),
        }

    def close(self) -> None:
        self.conn.close()


class LockedStore:
    """Serialises access to one Store from several worker threads."""

    def __init__(self, store: Store):
        self._store = store
        self._lock = threading.RLock()

    def __getattr__(self, name):
        attr = getattr(self._store, name)
        if not callable(attr):
            return attr

        def call(*args, **kwargs):
            with self._lock:
                return attr(*args, **kwargs)
        return call


def dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, default=_json_default)


def _json_default(o):
    if isinstance(o, datetime):
        return o.astimezone(UTC).isoformat()
    if hasattr(o, "__float__"):
        f = float(o)
        return int(f) if f.is_integer() else f
    return str(o)
