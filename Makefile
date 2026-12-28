.PHONY: help install db-up db-down db-reset db-psql migrate fetch fetch-all fetch-prints fetch-mps fetch-interpellations load ingest report eval-search test test-all lint fmt typecheck check

help:          ## List commands
	@grep -E '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | awk -F':.*## ' '{printf "  %-12s %s\n", $$1, $$2}'

install:       ## Install dependencies (uv)
	uv sync

db-up:         ## Start Postgres + pgvector
	docker compose up -d --wait db

db-down:       ## Stop the database (data is kept)
	docker compose down

db-reset:      ## Remove the database including data
	docker compose down -v

migrate:       ## Apply pending SQL migrations (src/sejm/db/migrations)
	uv run python -m sejm.db.migrate

db-psql:       ## psql console
	docker compose exec db psql -U sejm -d sejm

fetch:         ## Download one sitting (transcripts + votings) into data/raw (make fetch SITTING=69)
	@test -n "$(SITTING)" || { echo "usage: make fetch SITTING=<number>"; exit 2; }
	uv run python -m sejm.ingest.fetch $(SITTING)

fetch-all:     ## Download every past sitting of the term (many hours; a rerun continues)
	uv run python -m sejm.ingest.fetch --all

fetch-prints:  ## Download the prints list of the term into data/raw
	uv run python -m sejm.ingest.fetch --prints

fetch-mps:     ## Download the MPs and clubs lists of the term into data/raw
	uv run python -m sejm.ingest.fetch --mps

fetch-interpellations:  ## Download interpellations and their HTML bodies into data/raw
	uv run python -m sejm.ingest.fetch --interpellations

load:          ## Load data/raw into the database (after make migrate)
	uv run python -m sejm.db.load

ingest: db-up migrate load  ## Rebuild the database from the cache in data/raw (no downloads)

report:        ## Print a Markdown report about the loaded data
	@uv run python -m sejm.db.report

eval-search:   ## Score a search function on eval/pytania.jsonl (make eval-search SEARCH=module:function)
	@test -n "$(SEARCH)" || { echo "usage: make eval-search SEARCH=module:function"; exit 2; }
	@uv run python -m sejm.search.evaluate "$(SEARCH)"

test:          ## Tests (without tests that need the database)
	uv run pytest -m "not db"

test-all:      ## All tests (needs make db-up)
	uv run pytest

lint:          ## Lint (ruff)
	uv run ruff check .
	uv run ruff format --check .

fmt:           ## Format code
	uv run ruff check --fix .
	uv run ruff format .

typecheck:     ## Type check (pyright strict)
	uv run pyright

check: lint typecheck test  ## Everything CI checks
