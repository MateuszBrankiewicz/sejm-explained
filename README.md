# Sejm po ludzku (sejm-explained)

Asystent odpowiadający po polsku na pytania o pracę Sejmu, zawsze z cytatem i linkiem do źródła.
Dane: publiczne API Sejmu (`api.sejm.gov.pl`). Status: M1 (dane), szkielet projektu.

Dokumenty: [PRD](docs/prd.md) · [Roadmapa](docs/roadmap.md) · [Wyniki spike'u API](spike-api/WYNIKI.md)
· [Decyzje](docs/decyzje.md) · [Failure Analysis](FAILURE_ANALYSIS.md)

## Start

Wymagania: [uv](https://docs.astral.sh/uv/), Docker z Compose.

```bash
cp .env.example .env   # do pobierania danych ustaw SEJM_CONTACT_EMAIL (wymóg API Sejmu)
make install
make db-up      # Postgres 17 + pgvector na porcie 5433
make check      # lint + typy + testy
```

`make help` pokazuje wszystkie komendy.

## Struktura

```
src/sejm/
  ingest/   pobieranie z API Sejmu, cache surowych odpowiedzi, normalizacja
  db/       schemat i dostęp do bazy
  search/   BM25, wektory, RRF, reranker
  api/      FastAPI
tests/fixtures/  zapisane odpowiedzi API do testów
spike-api/       jednorazowy test API z 2026-12-05
docs/            PRD, roadmapa, dziennik decyzji, raport o danych
.claude/agents/  agenci Claude Code: analityk i reviewer
```

## Źródło danych

Dane pochodzą z API Sejmu RP. Dokumenty urzędowe nie są przedmiotem prawa autorskiego (art. 4 pr. aut.).
