# rotto-backend-task-harvey

Python crawler for UK listings on Indeed UK, LinkedIn and Reed: Postgres storage, incremental
reconciliation, evidence-based removal, cross-board dedupe with local embeddings.

```bash
docker compose up -d                     # Postgres
make crawl                               # one incremental run; run again for the next
make test                                # lifecycle fixture on an empty test DB
FIXTURE_PATH=/path/to/file.json make test
```

Proxy from `PROXY_URL` or `PROXY_HOST`/`PROXY_PORT`/`PROXY_USERNAME`/`PROXY_PASSWORD` (compose reads `.env`).
Every run rewrites `output/jobs.jsonl` (all rows, removed included) and `output/report.json`.

## How it works

Fetch, parse and persist are separate. `crawler/http.py` is the only network code: curl_cffi with Chrome TLS
impersonation through the proxy, one fresh residential IP per request, classified retries (block and TLS kill
→ 20 s/40 s, other errors 5 s/10 s), every attempt logged to the `requests` table with status, bytes, latency,
outcome and block reason. `crawler/parse/*` turn pages into job dicts. `crawler/db.py` is the only writer.
`crawler/sources/*` hold each board's strategy and a shared loop: list pages → reconcile → due details →
reconcile or removal evidence. Queries (town, big-city district, keyword) are scheduled least-recently-run first,
and queries that keep finding nothing back off, so runs resume where the last one stopped.

Reconciliation: new id → insert with `first_seen_at = last_seen_at`; seen again → `last_seen_at` only; content
differs → fields and `content_hash` update; reappearance → `removed_at` cleared, `first_seen_at` kept.
Refresh policy: detail fetched when new, when the list card changed since it was last seen (card hash, so a card
that phrases location differently from the detail page does not trigger endless re-fetches), when the last detail is
older than `DETAIL_REFRESH_DAYS` (3), or on reappearance; rows unseen on list pages for `STALE_RECHECK_DAYS` (2) get
a bounded re-check per run, by HEAD on Reed (410 = gone, ~1 KB instead of a 57 KB page). Removal evidence only: Reed HTTP 410 / expired page, LinkedIn "No longer accepting
applications" or 404, Indeed `expired` card flag. Blocks, empty searches and absence from search are never evidence.

Dedupe (`crawler/dedupe.py`): candidates from shared normalised company, shared normalised title, simhash bands and
nearest neighbours of a MiniLM sentence embedding (title + company + location + description, computed locally,
no API). A pair links on embedding cosine (≥ 0.86 same company, ≥ 0.94 across companies for agency reposts),
title similarity (≥ 0.7 over role words), location agreement (postcode districts, nations and towns; a generic
"United Kingdom" listing matches a town only when its own text names it) and no salary conflict. Any grade or shift
word on one side only (senior, graduate, maestro, part time, nights) is a different vacancy however similar the text.
Union-find assigns the earliest-seen id as `canonical_job_id`. Runs incrementally over rows touched in the run.

## Bot protection: what worked and what did not

- Indeed: plain `requests` → 403 Cloudflare challenge every time. Chrome-impersonated TLS passes search pages.
  Logged-out users get page 1 only (15 cards), `viewjob` and the homepage are login/challenge gated, so coverage
  comes from thousands of town × keyword searches and descriptions come from `rpc/jobdescs?jks=` (15 per call),
  which passes only with document-style headers: an `Accept: application/json` header triggers the challenge.
- LinkedIn: guest API fragments (`seeMoreJobPostings/search`, 10 cards, ~3 KB; `jobPosting/{id}`, ~7 KB) with no
  cookies. JobHunter's history showed LinkedIn throttles by IP (TLS resets, 429 on search), so IPs rotate per request,
  list pages of one query are fetched in parallel, and a 429 retries after 3 s since the next IP is already new
  (measured: every 429 in a 62-block window succeeded on the second attempt).
- Reed: no challenge; list pages carry structured cards in `__NEXT_DATA__`, details carry JSON-LD.
- Every request rotates both the exit IP (proxy session) and the browser TLS profile (`IMPERSONATE_PROFILES`), and the
  profile is logged per request so block rates can be compared per fingerprint. Worker, detail and re-check caps are per board (`WORKERS`, `WORKERS_<BOARD>`, `MAX_DETAILS_<BOARD>`, `STALE_RECHECK_<BOARD>`): LinkedIn's cheap fragments on fresh IPs run wider than Indeed's sticky sessions. Measured on Indeed: only the Chrome
  profile passes (the four others were challenged every time), and keeping one IP and cookie jar for a run of requests per
  worker (`STICKY_REQUESTS_INDEED`) cut its block rate from ~9% to ~1%. Challenges fall almost only on the first request
  of a fresh IP (15–32% of first requests, under 0.6% afterwards), so sessions run 80 requests on one IP held for 30 minutes
  (`PROXY_SESSION_MINUTES`) and a first-request challenge retries on a new IP after 3 s rather than backing off; LinkedIn and Reed sit at 0% on fresh IPs. Blocks back off 20 s/40 s; a run stops
  cleanly at its byte or time budget and the next run resumes from the least-recently crawled queries.
- Not used: Indeed's internal GraphQL API (`apis.indeed.com/graphql`, needs Indeed's client key), CAPTCHA services,
  accounts, or any proxy other than the one provided.

## Checking ourselves

`make audit N=25` re-fetches a random sample per board and diffs every exported field against the live page, the
same procedure the grading uses. `output/duplicates.jsonl` lists every linked pair with the evidence (text
similarity, title overlap, rule) so dedupe decisions can be reviewed one by one. Thresholds were calibrated
offline against labelled borderline pairs; the labelling tooling lives in `tools/` and is never called by the crawler.

## Tradeoffs

Indeed volume is bounded by query breadth, not pages; descriptions cost one request per 15 jobs. Reed detail pages
are the heaviest (~60 KB on the wire) but the only source of full text. Embeddings add a ~90 MB model to the image
in exchange for catching reworded reposts that hashing misses. Byte counts are exact: libcurl's debug callback counts request and response headers, the compressed body and TLS
records through the proxy, so a 3 KB LinkedIn fragment is booked at its real ~10 KB (headers are 5 KB) plus ~7 KB of
TLS handshake on a fresh connection, which is why LinkedIn reuses a connection for 5 requests (`STICKY_REQUESTS_LINKEDIN`): measured over 13k requests, the 6th request on one connection is throttled with 429 9.7% of the time and every other position under 0.3%.

`requests_blocked` counts every blocked attempt; `requests_failed` counts URLs still blocked or erroring after
retries, which is what actually cost coverage.

## Byte shares

Each board gets a share of the run's byte budget. `SOURCE_SHARES=auto` (default) sets it from the previous run's
measured yield y_i = new jobs / bytes: share_i = floor + (1 - n·floor) · y_i / Σy, floor 10% (`SHARE_FLOOR`) so every
board keeps doing lifecycle checks. Shares used are in `report.json` under `sources.shares`. A fixed split still works:
`SOURCE_SHARES=linkedin=0.45,indeed=0.30,reed=0.25`.

## Spending in step with new jobs

`MAX_RUN_MB` is a ceiling. With `REFERENCE_NEW_PER_GB` set, a run's budget is the ceiling scaled by the previous
run's new jobs per GB over that reference, floored at `MIN_RUN_FRACTION` (0.4) so lifecycle checks never stop: when
the boards have little new to offer, the crawler spends less rather than re-reading what it has. The loop
(`scripts/loop.sh`) starts one run per `LOOP_PERIOD_S` (hourly) measured from run start, so hourly spend is bounded by
the ceiling whatever the run's duration. Measured across the three boards, UK postings visible to the crawler arrive
at roughly 15k a day (LinkedIn ~5k, Indeed ~6k, Reed ~3.5k by posted date), which at measured yields costs about
700 MB a day to capture plus ~150 MB of lifecycle re-checks: the steady-state floor the ceiling is set above.

## Cost

`estimated_cost_usd` = wire GB × `PROXY_USD_PER_GB` (default 8). `MAX_TOTAL_GB` stops a run before it starts once the
bytes logged across all runs reach the cap, so an allowance is never run dry by an unattended loop. Measured per 1,000 pages: Indeed search ≈ 95 MB,
Reed ≈ 60 MB, LinkedIn ≈ 8 MB, i.e. roughly $0.76, $0.48 and $0.06 per 1,000 pages.
