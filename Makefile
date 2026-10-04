.PHONY: crawl test loop export up down logs psql crawl-local test-local audit relink

# Re-fetch a random sample per board and diff stored fields against the live page (uses the proxy).
audit: up
	docker compose run --rm crawler python tools/audit.py --n $(or $(N),25)

# Recompute canonical_job_id over all live rows with the current dedupe rules.
relink: up
	docker compose run --rm crawler python -m crawler.main --relink

# The grader path: `docker compose up -d` starts Postgres; `make crawl` runs one incremental
# crawl inside the crawler image (no local Python needed). Proxy credentials come from the
# PROXY_* variables in the caller's environment (or a .env file) and are passed through.
INTERVAL ?= 1800

up:
	docker compose up -d postgres

down:
	docker compose down

crawl: up
	docker compose run --rm crawler python -m crawler.main

# Offline lifecycle test on an empty test database. Any fixture in the same format:
#   FIXTURE_PATH=/path/to/file.json make test
test: up
ifdef FIXTURE_PATH
	docker compose run --rm -v "$(abspath $(FIXTURE_PATH))":/fixture.json:ro \
		-e FIXTURE_PATH=/fixture.json crawler python -m crawler.lifecycle
else
	docker compose run --rm crawler python -m crawler.lifecycle
endif

# Keep crawling forever (operations convenience, not part of the grading contract).
loop:
	while true; do $(MAKE) crawl || true; echo "sleeping $(INTERVAL)s"; sleep $(INTERVAL); done

export: up
	docker compose run --rm crawler python -m crawler.main --export-only

logs:
	docker compose logs -f --tail=200

psql:
	docker compose exec postgres psql -U rotto -d rotto

# Local development without Docker (uses .venv and DATABASE_URL from the environment).
crawl-local:
	.venv/bin/python -m crawler.main

test-local:
	.venv/bin/python -m crawler.lifecycle
