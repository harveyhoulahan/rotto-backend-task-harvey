# rotto-backend-task-harvey

UK job crawler for Indeed, LinkedIn and Reed. Python, Postgres, incremental, evidence-based removal, cross-board dedupe.

```bash
docker compose up -d                       # Postgres
make crawl                                 # one incremental run (default 60 min / 800 MB)
make test                                  # every fixture in tests/fixtures, each run applied twice, no network
FIXTURE_PATH=/path/to/file.json make test
```

Proxy: `PROXY_URL`, or `PROXY_HOST` (host, `host:port` or URL) plus `PROXY_USERNAME` / `PROXY_PASSWORD`.
Each run rewrites `output/jobs.jsonl` (every row, removed included) and `output/report.json`.
The final export is committed as `output/jobs.jsonl.gz` through Git LFS (`gunzip -k` it to get `jobs.jsonl`).

## How it works

- **Layers.** `crawler/http.py` fetches, `crawler/parse/` parses, `crawler/db.py` writes. `crawler/sources/` holds
  each board's strategy around one loop: re-check stale rows, list pages, reconcile cards, fetch due details.
- **Queries.** Towns, districts, keywords and Reed's search sitemap. LinkedIn searches run over 30 days, then 7 as a
  freshness revisit; each Indeed search has a date and a relevance view (logged out, each shows 15 jobs). Untried
  searches go first; on Indeed they alternate with revisits of productive ones. A first sweep ends after pages with
  nothing new (5 on LinkedIn, 2 on Reed); a revisit stops at the first.
- **Reconciliation.** New: insert. Seen: advance `last_seen_at`. Changed: update fields and `content_hash`.
  Reappeared: clear `removed_at`, keep `first_seen_at`. A new job whose detail fails gets no row until one succeeds.
- **Refresh.** Details are fetched when a job is new, its card changed, its detail is over `DETAIL_REFRESH_DAYS` (3)
  old, or it reappears. Each run first re-checks rows missing from search, bounded per board.
- **Removal needs evidence.** Reed not live or 404/410, LinkedIn closed or 404, Indeed's expired flag. Blocks, failed
  pages, cut-short runs and absence never remove. SIGTERM exits cleanly; a killed run is closed on the next start.
- **Dedupe.** Candidates by company, title, simhash and nearest neighbours of a local MiniLM embedding. Links need
  text similarity (≥ 0.86 same company, ≥ 0.94 across names, ≥ 0.85 for the same title and town on another board),
  title overlap ≥ 0.7, matching location and no salary conflict; a one-sided grade or shift word blocks the link.
  Every copy gets the earliest-seen id as `canonical_job_id`.
- **Fixtures.** `make test` replays Rotto's format through the same `Store` the crawler writes with, checks counts,
  the exact row set and hashes, then applies each run again and requires no change.

## Bot protection and cost

- **Indeed.** Plain requests get a Cloudflare 403; Chrome TLS impersonation passes. Logged out, search shows page 1
  only and job pages are gated, so coverage comes from many searches and descriptions from `rpc/jobdescs`, 15 per
  call. Challenges hit a fresh IP's first request, so each worker keeps its IP for 80 requests (blocks 4.3% → 0.3%).
- **LinkedIn.** Logged-out guest fragments, 10 per page. The 6th request on a connection drew a 429 9.7% of the time,
  so connections are capped at 5 (blocks 1.3% → 0.04%).
- **Reed.** No challenge. Details come from the job JSON Reed's pages load when logged out (5 KB against 113 KB, same
  fields on 24 of 24 jobs), with the page as fallback; search asks for 500 cards a page. Reed went from 7.7k to
  ~150k new jobs per GB.
- **Detection.** Blocks are read from page titles and challenge widgets only, never advert text. A transport error
  retries on a new IP. If half a board's last 30 requests were blocked it pauses 90 s, doubling to 10 min: when the
  proxy's IPs are refused wholesale (twice, 93% of fresh Indeed IPs for minutes), retrying only adds blocks.
- **Not used.** Indeed's internal GraphQL API, accounts, CAPTCHA services, other proxies.

| Per 1,000 pages, at $8/GB | MB | USD |
|---|---|---|
| Reed job JSON / search (500 cards) | 4.9 / 208 | 0.04 / 1.67 |
| LinkedIn detail / search | 16 / 11 | 0.13 / 0.09 |
| Indeed search / descriptions (15 jobs) | 116 / 30 | 0.93 / 0.24 |

## Measured

| | |
|---|---|
| Block rate | 0.30% of 449k requests over 58 hourly runs, proxy-pool episodes included |
| New jobs per GB | 33k: 332k jobs (331k live, 278k distinct after dedupe) on the 10 GB allowance |
| Field accuracy | 265 of 267 sampled rows match the live board field by field (`make audit`) |
| Dedupe, cross-board | same employer: precision 1.00, recall 0.98; different names: 0.89 / ~1.0 |
| Dedupe, random links | 82.5% strict, 93% lenient |

Dedupe was judged offline with a model in `tools/`; the crawler makes no model calls.

## Tradeoffs

- **Conservative bytes.** Headers, compressed bodies and TLS handshakes are counted; against a byte-counting relay,
  real tunnel bytes were 77–100% of that, so cost and yield are understated.
- **Budget follows yield.** Each board's byte share tracks its last run's new jobs per byte, with a 10% floor for
  lifecycle checks; a fresh database starts from measured yields.
- **Values as shown.** Typos such as "£13.35/yr" are kept; weekly or monthly pay keeps its amount, period null.
- **Indeed removal.** No public not-found page, so only the expired flag removes; stale Indeed rows live longer.
