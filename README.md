# rotto-backend-task-harvey

Python crawler for UK listings on Indeed UK, LinkedIn and Reed, stored in Postgres with
cross-board dedupe, incremental reconciliation and evidence-based removal.

## Run

```bash
docker compose up -d        # Postgres
make crawl                  # one incremental run; run again for the next
make test                   # offline lifecycle fixture on an empty test DB
FIXTURE_PATH=/path/to/file.json make test
```

Proxy comes from `PROXY_URL` or `PROXY_HOST` / `PROXY_PORT` / `PROXY_USERNAME` / `PROXY_PASSWORD`
(`.env` is read by compose). Each run rewrites `output/jobs.jsonl` and `output/report.json`.

## How it works

`crawler/http.py` fetches with curl_cffi impersonating Chrome through the proxy, classifies every
response (ok, blocked, not_found, empty, error) and logs each attempt to the `requests` table.
`crawler/parse/*` turn pages into job dicts: Reed from JSON-LD, LinkedIn from the guest API
fragments, Indeed from the embedded mosaic and `_initialData` JSON. `crawler/db.py` is the only
writer: it inserts new ids, advances `last_seen_at`, updates content and `content_hash` when
fields change, and sets `removed_at` only with evidence. `crawler/dedupe.py` links copies across
boards with company blocking, title similarity and description simhash plus hashed-vector cosine.

Refresh policy: a listing's detail page is fetched when it is new, when its list-page fields
changed, when its last detail fetch is older than `DETAIL_REFRESH_DAYS` (3), or when a removed
listing reappears. Rows unseen on list pages for `STALE_RECHECK_DAYS` (2) get a bounded detail
re-check per run; a 404/410 or an explicit expired/closed page is removal evidence, a block or
an empty search is not.

## Bot protection, tradeoffs, cost

Filled in from the live runs: what passed on each board, what did not, cost per 1,000 pages
from the request log.
