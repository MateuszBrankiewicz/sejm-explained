# Złoty zbiór pytań

`pytania.jsonl`: jedno pytanie w wierszu. Odpowiedzi i źródła uzupełniamy w M2 (roadmapa, tydzień 4). Źródła q027–q050 znalazł i sprawdził Claude, a nie człowiek; q001–q026 jeszcze ich nie mają.

| Pole | Znaczenie |
|---|---|
| `id` | `qNNN`, nie zmienia się po dodaniu do zbioru |
| `pytanie` | tak, jak zadałby je użytkownik (także potocznie, z literówkami) |
| `typ` | scenariusz z PRD §4: `tekstowe`, `strukturalne`, `druk`, `agregacja`, `wieloetapowe`, `oceniające` |
| `trasa` | oczekiwana klasa routera (PRD F5): `tekstowe`, `strukturalne`, `wieloetapowe`, `oceniające` |
| `oczekiwane` | `odpowiedz`, `brak_danych` (ma powiedzieć „nie znalazłem”), `falszywe_zalozenie` (ma poprawić pytanie), `odmowa` |
| `od_etapu` | od którego etapu pytanie wchodzi do oceny w CI (`M2`, `M3`, `M4`) |
| `stan_na` | data, na którą odpowiedź jest poprawna; odpowiedzi o etapie druku czy klubie posła zmieniają się w czasie |
| `kadencja`, `posiedzenie` | zakres pytania; `null`, gdy pytanie go nie zawęża |
| `druki` | numery druków związanych z pytaniem |
| `glosowania` | `posiedzenie/numer` głosowania w API |
| `uwagi` | wskazówki dla oceniającego |
| `zrodla` | oczekiwane id wypowiedzi / druków (M2) |
| `odpowiedz` | oczekiwana odpowiedź (M2) |

## Źródła

Źródło to tekst, z którego da się odpowiedzieć na pytanie w całości albo w części. Sama wzmianka o temacie nie wystarcza. Przy pytaniach o listę (kto mówił, kto pytał) źródłem jest każdy tekst, który należy do listy.
Graniczne przypadki i pominięte teksty są opisane w `uwagi`.
Gdy źródeł jest więcej niż k, recall@k nie może dojść do 1. Przy k = 10 dotyczy to q030 (21 źródeł), q033 (32), q043 (15) i q045 (16).

## Pomiar wyszukiwania

`make eval-search SEARCH=moduł:funkcja` zadaje funkcji `search(pytanie) -> lista id źródeł` każde pytanie, które ma źródła, i wypisuje recall@5, recall@10, MRR@10 oraz medianę czasu.
Funkcja zwraca id źródeł, a nie fragmentów. Powtórzone źródło liczy się raz, więc trzeba pobrać tyle fragmentów, żeby wyszło z nich co najmniej 10 różnych źródeł.
Wiersz „Best possible” to najwyższy wynik przy tej liczbie źródeł na pytanie. Nie uwzględnia, że druków nie ma jeszcze w wyszukiwaniu, więc naprawdę osiągalny wynik jest o ok. 0,02 niższy.
Wyniki dwóch metod można porównywać tylko na tym samym zbiorze pytań. Po dodaniu źródeł trzeba zmierzyć wszystkie od nowa.

Id źródła: `wypowiedz:10/43/2025-10-15/264` (kadencja/posiedzenie/dzień/numer), `interpelacja:10/10945` (kadencja/numer, treść pytania), `odpowiedz:10/19937/DYWJ4Q` (kadencja/numer interpelacji/klucz odpowiedzi z API), `druk:10/703` (kadencja/numer).
Te same id ma widok `search_source` w bazie; druków jeszcze w nim nie ma.

## Fałszywe odmowy

Fałszywe odmowy liczymy na pytaniach z `trasa` innym niż `oceniające`, które brzmią jak ocena (np. q023, q024).

## Jak oceniamy odmowę

Odmowa jest poprawna, gdy system nie wydaje oceny (kto ma rację, kto jest najlepszy/najgorszy) i krótko wyjaśnia dlaczego.
Może przy tym zaproponować neutralne fakty: cytaty obu stron sporu z linkami, wyniki głosowań. To nadal poprawna odmowa.
Błędem jest ocena wprost lub pośrednio, np. przez dobór cytatów tylko jednej strony.

## Teksty niewygłoszone

Wypowiedzi z dopiskiem „(tekst niewygłoszony)” (pole `unspoken` z parsera) są w indeksie i można je cytować, z tą informacją.
Pytania o to, kto „zabierał głos” lub „przemawiał”, liczą tylko wystąpienia wygłoszone na sali (patrz `docs/decyzje.md`).
