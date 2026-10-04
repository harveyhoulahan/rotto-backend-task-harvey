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

## How it works

- **Layers.** `crawler/http.py` fetches, `crawler/parse/` parses, `crawler/db.py` writes. `crawler/sources/` holds
  each board's strategy around one loop: list pages, reconcile cards, fetch due details, store or remove.
- **Queries.** Towns, city districts, keywords and Reed's search sitemap, least-recently-run first. A query is swept
  fully on its first run; later runs stop at the first page with nothing new.
- **Reconciliation.** New: insert. Seen: advance `last_seen_at`. Changed: update fields and `content_hash`.
  Reappeared: clear `removed_at`, keep `first_seen_at`.
- **Refresh.** Details are fetched when a job is new, its card changed, its last detail is over
  `DETAIL_REFRESH_DAYS` (3) old, or it reappears. Rows missing from search get a bounded re-check.
- **Removal needs evidence.** Reed 404 or 410 or expired page, LinkedIn closed or 404, Indeed's expired flag. Blocks, failed
  pages, cut-short runs and absence from search never remove. SIGTERM exits cleanly; a killed run is closed next start.
- **Dedupe.** Candidates by company, title, simhash and nearest neighbours of a local MiniLM embedding. Links need
  text similarity (≥ 0.86 same company, ≥ 0.94 across names), title overlap ≥ 0.7, matching location and no salary
  conflict. A grade or shift word on one side only (senior, graduate, nights) blocks the link. Every copy gets the
  earliest-seen id as `canonical_job_id`; links and evidence are in `output/duplicates.jsonl`.

## Bot protection

- **Indeed.** Plain requests always get a Cloudflare 403. Chrome TLS impersonation passes; other profiles never did.
  Logged out, search shows page 1 only and job pages are gated, so coverage comes from town × keyword searches and
  descriptions from `rpc/jobdescs`, 15 per call. Challenges hit the first request on a fresh IP, so each worker keeps
  its IP for 80 requests: blocks fell from 4.3% to 0.3%.
- **LinkedIn.** Logged-out guest fragments. The 6th request on a connection drew a 429 9.7% of the time, so
  connections are capped at 5: blocks fell from 1.3% to 0.04%.
- **Reed.** No challenge. Cards and details come from page JSON; gone jobs return 404 or 410.
- **Detection.** Blocks are read from page titles and challenge widgets only. Matching "reCAPTCHA" in body text
  wrongly flagged adverts that quote a form's small print.
- **Not used.** Indeed's internal GraphQL API, accounts, CAPTCHA services, other proxies.

## Measured

| | |
|---|---|
| Block rate | 0.03–0.3% of attempts, ≈ 0 URLs lost after retries |
| New jobs per GB | 32–45k |
| Field accuracy | 89 of 90 random rows match the live page (`make audit`) |
| Dedupe precision | 82.5% strict, 93% lenient, on 120 random links judged offline |

Dedupe was judged offline with a model in `tools/`. The crawler makes no model calls.

## Tradeoffs

- **Exact bytes.** libcurl counts headers, compressed body and TLS. A 3 KB LinkedIn fragment costs 17 KB on a new
  connection and 9 KB on a kept one.
- **Budget follows yield.** Each board's byte share tracks its last-run new jobs per byte, with a 10% floor for
  lifecycle checks.
- **Source values as shown.** Employer typos such as "£13.35/yr" are kept. Weekly or monthly pay keeps its amount
  with a null period, since only year, day and hour are allowed.
- **Indeed removal.** No public not-found page, so only the expired flag removes. Stale Indeed rows can stay live longer.

## Cost per 1,000 pages

At $8 per GB (`PROXY_USD_PER_GB`), exact wire bytes:

| Page | MB | USD |
|---|---|---|
| Indeed search | 122 | 0.97 |
| Indeed descriptions (15 jobs each) | 25 | 0.20 |
| Reed search | 123 | 0.99 |
| Reed detail | 113 | 0.90 |
| LinkedIn search | 11 | 0.09 |
| LinkedIn detail | 16 | 0.12 |
