# Dziennik decyzji

Każda decyzja: data, co porównałem, co wyszło, co wybrałem (3–5 zdań). Zasada 4 z roadmapy.

## 2026-12-06 — Jeden Postgres na wszystko
Wyszukiwanie pełnotekstowe, wektory (pgvector) i dane strukturalne w jednej bazie. Mniej infrastruktury i łatwy start;
wymiana na dedykowaną bazę wektorową tylko, jeśli pomiar w M2 pokaże, że pgvector nie wystarcza.

## 2026-12-06 — Python
Ekosystem AI (RAGAS, DeepEval, LangGraph, PydanticAI, Unsloth) jest w Pythonie; typowanie przez Pydantic i pyright w trybie strict.

## 2026-12-06 — Teksty niewygłoszone a „kto zabierał głos”
Posłowie mogą złożyć do protokołu tekst, którego nie wygłosili; API oznacza go dopiskiem „(tekst niewygłoszony)”, a parser polem `unspoken`.
Na posiedzeniu 69 (18.11.2026) to duża część wpisów: np. 19 z 20 wpisów posła Józefaciuka. Wybrałem: takie teksty są w indeksie i można je cytować
z tą informacją, ale pytania o to, kto zabierał głos lub przemawiał w debacie, liczą tylko wystąpienia wygłoszone. Inaczej statystyki aktywności
mierzyłyby liczbę złożonych tekstów, a nie wystąpień (złoty zbiór: q014, q024).

## 2026-12-19 — Schemat bazy
Migracje to czysty SQL: numerowane pliki w `src/sejm/db/migrations` i mały skrypt z tabelą `schema_migrations`. Odrzuciłem Alembic i SQLAlchemy, bo dokładają warstwy bez ORM-a, a SQL ma być pisany i rozumiany wprost. Zmiana już zastosowanej migracji to błąd, poprawki idą nową migracją.
Klucze są naturalne, z API, i zawsze zawierają kadencję. Dzięki temu ponowny ingest to `INSERT … ON CONFLICT`.
Klub posła w dniu wypowiedzi: API posła podaje tylko obecny klub, więc historię (`mp_club_membership`, okresy bez nakładania się) odtwarzamy z klubu zapisanego przy każdym głosie imiennym i z codziennych migawek listy posłów. Zmianę klubu datujemy na pierwsze głosowanie w nowym klubie. Klub przy wypowiedzi daje widok `statement_club`, nie kolumna, żeby przebudowa historii nie wymagała poprawiania wypowiedzi.
Wypowiedź dzieli się na segmenty (`statement_segment`): wymiana z marszałkiem w środku wypowiedzi to osobny segment, więc fragmenty do wyszukiwania (M2) nie przypiszą słów marszałka mówcy. Wtrącenia trzymamy jako JSONB w segmencie, bo nie są odpytywane osobno.
Do zrobienia: kolumny głosowań i druków są wzięte z dokumentacji, bo 2026-12-19 API nie odpowiadało. Po pobraniu prawdziwych odpowiedzi sprawdzić je i poprawić migracją 002. Embeddingi dojdą w M2, gdy znany będzie wymiar wektora.
