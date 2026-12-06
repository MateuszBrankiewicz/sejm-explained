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
