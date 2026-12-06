.PHONY: help install db-up db-down db-reset db-psql test test-all lint fmt typecheck check

help:          ## Lista komend
	@grep -E '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | awk -F':.*## ' '{printf "  %-12s %s\n", $$1, $$2}'

install:       ## Instalacja zależności (uv)
	uv sync

db-up:         ## Start Postgresa + pgvector
	docker compose up -d --wait db

db-down:       ## Stop bazy (dane zostają)
	docker compose down

db-reset:      ## Usunięcie bazy razem z danymi
	docker compose down -v

db-psql:       ## Konsola psql
	docker compose exec db psql -U sejm -d sejm

test:          ## Testy (bez testów wymagających bazy)
	uv run pytest -m "not db"

test-all:      ## Wszystkie testy (wymaga make db-up)
	uv run pytest

lint:          ## Ruff
	uv run ruff check .
	uv run ruff format --check .

fmt:           ## Formatowanie
	uv run ruff check --fix .
	uv run ruff format .

typecheck:     ## Pyright (strict)
	uv run pyright

check: lint typecheck test  ## Wszystko, co sprawdza CI
