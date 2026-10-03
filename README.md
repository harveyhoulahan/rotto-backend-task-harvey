# rotto-backend-task-harvey

Python crawler for UK jobs on Indeed UK, LinkedIn and Reed: Postgres storage, incremental reconciliation,
evidence-based removal, cross-board dedupe with local sentence embeddings.

```bash
docker compose up -d                       # Postgres
make crawl                                 # one incremental run (default cap 60 min / 800 MB); run again for the next
make test                                  # lifecycle fixture on an empty test DB, no network
FIXTURE_PATH=/path/to/file.json make test
```

Proxy from `PROXY_URL`, or `PROXY_HOST` (a bare host, `host:port` or a URL) with `PROXY_USERNAME`/`PROXY_PASSWORD`
and optional `PROXY_PORT`. Every run rewrites `output/jobs.jsonl` (all rows, removed included) and `output/report.json`.

## How it works

Fetch, parse and persist are separate. `crawler/http.py` is the only network code, `crawler/parse/` turns pages into
job dicts, `crawler/db.py` is the only writer, and `crawler/sources/` holds each board's strategy around one shared
loop: list pages, reconcile cards, fetch due details, store or record removal evidence. Queries (towns, big-city
districts, keywords, Reed's own search sitemap) are scheduled least-recently-run first; a query is swept to the end
on its first run, later runs stop at the first page with nothing new, and unproductive queries back off.

**Reconciliation.** New id: insert, `first_seen_at = last_seen_at`. Seen again: advance `last_seen_at`. Content differs:
update fields and `content_hash`. Reappearance: clear `removed_at`, keep `first_seen_at`. A detail page is fetched
when the job is new, when its list card changed since it was last seen, when the last detail is older than
`DETAIL_REFRESH_DAYS` (3) so detail-only edits are found, or on reappearance. Rows unseen in search for
`STALE_RECHECK_DAYS` get a bounded re-check (an HTTP HEAD on Reed). **Removal needs evidence:** Reed 410 or expired
page, LinkedIn "no longer accepting applications" or 404, Indeed's expired card flag. Blocks, failed pages, cut-short
runs and absence from search never remove anything; SIGTERM finishes cleanly and a killed run is closed on the next start.

**Dedupe.** Candidates come from shared company, shared title, simhash bands and nearest neighbours of a MiniLM
embedding computed locally. A pair links on text similarity (≥ 0.86 same company, ≥ 0.94 across company names for
agency reposts), title overlap ≥ 0.7, agreeing location (postcode districts, nations, towns; a generic "United
Kingdom" advert matches a town only if its text names it) and no salary conflict. A grade or shift word on one side
only (senior, graduate, part time, nights) means a different vacancy however similar the text. Union-find gives every
copy the earliest-seen id as `canonical_job_id`; every link and its evidence is in `output/duplicates.jsonl`.

## Bot protection: what worked and what did not

- **Indeed**: plain requests get a Cloudflare 403 every time; Chrome TLS impersonation (curl_cffi) passes, other
  browser profiles never did. Logged out, search shows page 1 only and `viewjob` is gated, so coverage comes from
  thousands of town × keyword searches, and descriptions from `rpc/jobdescs` (15 per call, document headers only).
  Challenges land almost only on the first request of a fresh IP (15–32% of them, under 0.6% after), so each worker
  keeps one IP for 80 requests: block rate fell from 4.3% to 0.3%.
- **LinkedIn**: logged-out guest fragments, no cookies. It allows five requests per connection: the sixth drew a 429
  9.7% of the time, every other position under 0.3%. Five per connection took blocks from 1.3% to 0.04%; a 429 retries
  after 3 s on a new IP.
- **Reed**: no challenge; cards in `__NEXT_DATA__`, details in page JSON, and it answers HEAD with 410 for gone jobs.
- Block detection reads the page title and challenge widgets only: matching "reCAPTCHA" in body text once flagged real
  adverts that quote a form's small print.
- Not used: Indeed's internal GraphQL API, accounts, CAPTCHA services, any other proxy.

## Measured

| | |
|---|---|
| Block rate, recent runs | 0.03–0.3% of attempts; URLs lost after retries ≈ 0 |
| New jobs per GB | 32–45k on exact bytes |
| Field accuracy | 89 / 90 random rows match the live page field by field (`make audit`) |
| Dedupe precision | 82.5% (strict) to 93% (lenient) of 120 random links judged the same vacancy offline |

Dedupe precision was measured with an offline judge model in `tools/`; the crawler itself makes no model calls.

## Tradeoffs

Bytes are counted exactly (libcurl's debug callback: headers, compressed body, TLS records), which showed LinkedIn's
3 KB fragments cost 17 KB on a fresh connection and 9 KB on a kept one. Each board's byte share follows the previous
run's measured yield (new jobs per byte) with a 10% floor so lifecycle checks continue, and an unattended loop scales
its budget with yield, spending less when the boards have little new. Values are stored as the board shows them, so
employer typos such as "£13.35/yr" stay; weekly or monthly pay keeps its amount with a null period, since only
year, day and hour are allowed. Indeed shows no public not-found page, so its rows are only removed on the expired
flag: correct, but stale Indeed rows can stay live longer than on the other boards.

## Cost per 1,000 pages

Exact wire bytes, at `PROXY_USD_PER_GB` = 8: Indeed search 122 MB ($0.97), Indeed descriptions 25 MB ($0.20, 15
jobs each), Reed search 123 MB ($0.99), Reed detail 113 MB ($0.90), LinkedIn search 11 MB ($0.09), LinkedIn
detail 16 MB ($0.12).
