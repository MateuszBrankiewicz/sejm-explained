# Spike API Sejmu: wyniki (2026-12-05)

Skrypt: [sejm_spike.py](sejm_spike.py) (tylko stdlib, `python3 sejm_spike.py`).
Surowe wyniki: [spike_output.txt](spike_output.txt) (pierwszy przebieg, w połowie padł lokalny DNS)
i [spike_output2.txt](spike_output2.txt) (powtórka brakującej części, bez błędów).
Dokumentacja: https://api.sejm.gov.pl/sejm.html, https://api.sejm.gov.pl/eli.html, specyfikacje OpenAPI.

## Pokrycie danych

| Kadencja | Posiedzenia | Okres | Stenogramy (HTML + PDF) | Głosowania imienne |
|---|---|---|---|---|
| 10 | 72 (ostatnie zaplanowane na 2026-12-17) | 2023-11-13 – trwa | tak | tak |
| 9 | 81 | 2019–2023 | tak | tak |
| 8 | 86 | 2015–2019 | tak | tak |
| 7 | 102 | 2011–2015 | tak | tak |
| 5–6 | 0 (pusta lista) | — | nie | nie |

Lista kadencji w `/sejm/term` sięga do 1991 r., ale posiedzenia są dostępne dopiero od kadencji 7.
Sprawdzono pierwsze i ostatnie posiedzenie każdej kadencji (w 10. także jedno ze środka), nie wszystkie.

## Ograniczenia i zachowanie API

- **Limit zapytań:** dokumentacja go nie podaje, a 10 zapytań bez przerwy dostało same kody 200. Nie ma nagłówków o limitach.
  Większego obciążenia nie testowano.
- **Uwierzytelnianie:** brak.
- **Licencja:** strony API jej nie podają, ale nie jest potrzebna. Dokumenty urzędowe są wyłączone z prawa autorskiego (art. 4 pr. aut.), a ustawa o otwartych danych dopuszcza ponowne wykorzystanie bez warunków.
  Wyjątki: zdjęcia posłów (linkować, nie kopiować), wideo (osadzać z YouTube), załączniki do interpelacji (filtrować dane osób trzecich).
- **Paginacja:** domyślnie `limit=50`, ale górnej granicy praktycznie nie ma (`interpellations?limit=5000` zwróciło 5000).
  `prints` bez parametrów zwraca wszystkie druki kadencji (3705 w kadencji 10).
  W ELI `/changes/acts` zwraca maksymalnie 500 wpisów.
- **Szybkość:** mediana 0,7–0,9 s. Wolne są PDF-y stenogramów (2,6 MB w 29–36 s)
  i niektóre listy wypowiedzi (5–9 s).
- **Cache:** brak ETag i Cache-Control, są tylko `Access-Control-Max-Age: 7200` i `Content-Language`.
- **Formaty:** dane w JSON, wypowiedzi w HTML (jedna wypowiedź na endpoint), stenogram dnia w PDF.
  Część odpowiedzi na interpelacje istnieje tylko jako PDF (`replies[].attachments`).
- **Numery druków** są unikalne tylko w obrębie kadencji.
- **Wyszukiwanie głosowań** (`dateFrom`, `dateTo`, `proceeding`, `title`) jest opisane w sejm.html, ale nie ma go w OpenAPI.
- **Wersjonowanie:** stałe `1.0`, a zmiany są tylko w „Historii zmian” (2025-08-07, 2026-02-18, 2026-08-25).

## Wnioski dla ingestu

1. Projektować pod wolny serwer, nie pod limity: timeout ok. 60 s, kilka ponownych prób z odstępem, 1–2 zapytania na sekundę z grzeczności.
2. Pobierać wypowiedzi w HTML i pomijać PDF-y stenogramów, bo HTML jest już podzielony według mówców.
3. Klucz druku to `(kadencja, numer)`.
4. Pomijać przyszłe posiedzenia (data > dziś) i wracać do nich w kolejnym przebiegu przyrostowym.
5. Do odpowiedzi na interpelacje potrzebna jest ekstrakcja tekstu z PDF.
6. Kadencja 9 jest bezpieczna do włączenia, a 7–8 też są dostępne.

## Nie sprawdzono

- Struktury HTML pojedynczej wypowiedzi (pola mówcy, klubu, punktu porządku). To następny krok M1.
- Pokrycia wszystkich posiedzeń, a nie tylko próbek.
- Interpelacji, komisji i procesu legislacyjnego poza paginacją.
