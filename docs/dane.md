# Raport o danych

> Stan bazy: 2026-12-27, 10. kadencja, wszystkie posiedzenia do 2026-12-18. Tabele z `make report`, bez interpelacji.

## Wnioski

_Do napisania._

## Zakres

| Co | Liczba |
|---|---|
| Posiedzenia na liście | 73 |
| Posiedzenia z wypowiedziami | 72 |
| Dni z wypowiedziami | 218 |
| Pierwszy dzień z wypowiedziami | 2023-11-13 |
| Ostatni dzień z wypowiedziami | 2026-12-18 |
| Wypowiedzi | 53233 |
| Wygłoszone | 47784 |
| Niewygłoszone | 5449 |
| Fragmenty | 110362 |
| Głosowania | 5814 |
| Zapisy głosów (z nieobecnymi) | 2672338 |
| Druki (z dodatkowymi) | 6399 |
| Posłowie na liście (także z wygasłym mandatem) | 499 |

## Mówcy

| Co | Liczba |
|---|---|
| Osoby z listy posłów z wypowiedzią | 492 |
| Osoby z listy posłów z wypowiedzią wygłoszoną | 492 |
| Mówcy bez identyfikatora posła w API | 140 |
| Wypowiedzi mówców bez identyfikatora posła | 1792 |

### Najczęściej zabierający głos

| Mówca | Wypowiedzi wygłoszone |
|---|---|
| Witold Tumanowicz | 1678 |
| Jarosław Sachajko | 1594 |
| Marcin Józefaciuk | 801 |
| Grzegorz Lorek | 687 |
| Małgorzata Pępek | 656 |
| Lidia Czechak | 628 |
| Bożena Lisowska | 563 |
| Tadeusz Tomaszewski | 509 |
| Wioletta Maria Kulpa | 506 |
| Mariusz Krystian | 477 |

Liczba wejść na mównicę, nie czas ani długość; bez prowadzenia obrad.

## Długość

| Co | Liczba | Min | P10 | Mediana | P90 | P99 | Maks |
|---|---|---|---|---|---|---|---|
| Wypowiedzi wygłoszone | 47784 | 8 | 694 | 1170 | 4221 | 11236 | 79404 |
| Wypowiedzi niewygłoszone | 5449 | 82 | 525 | 1407 | 3080 | 6040 | 25519 |
| Fragmenty | 110362 | 4 | 167 | 1133 | 1470 | 1498 | 1500 |

## Braki i dziwne rekordy

| Co | Liczba | Udział | Przykład |
|---|---|---|---|
| Puste wypowiedzi | 0 | 0.0% | – |
| Krótkie wypowiedzi | 6 | <0.1% | 1/2023-11-13/26 |
| Bez godziny rozpoczęcia | 26 | 0.1% | 1/2023-11-13/2 |
| Bez godziny zakończenia | 51 | 0.1% | 1/2023-11-13/2 |
| Wypowiedzi osób z listy posłów bez znanego klubu w tym dniu | 0 | 0.0% | – |
| Wypowiedzi z więcej niż jednym mówcą (zwykle wejście marszałka) | 4670 | 8.8% | 1/2023-11-13/27 |
| Krótkie fragmenty | 6007 | 5.4% | 1/2023-11-13/26/0/0 |
| Posiedzenia bez wczytanych wypowiedzi (także przyszłe) | 1 | 1.4% | 73 |
| Wczytane dni bez żadnej wypowiedzi | 0 | 0.0% | – |

## Głosowania

| Rodzaj | Liczba |
|---|---|
| ELECTRONIC | 5804 |
| ON_LIST | 10 |

### Zapisy głosów

| Głos | Liczba | Udział w zapisach |
|---|---|---|
| YES | 1252427 | 46.9% |
| NO | 1067225 | 39.9% |
| ABSENT | 169507 | 6.3% |
| ABSTAIN | 153340 | 5.7% |
| PRESENT | 25562 | 1.0% |
| VOTE_VALID | 4277 | 0.2% |
