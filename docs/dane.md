# Raport o danych

> Stan bazy: 2026-12-27, 10. kadencja, wszystkie posiedzenia do 2026-12-18. Tabele z `make report`, bez interpelacji.

## Wnioski

### Kompletność i błędy w źródle

- **Wypowiedzi są kompletne względem list z API.** Wszystkie 53 233 wypowiedzi z 218 dni są w bazie, a posiedzenie 73 jest puste, bo odbędzie się dopiero 13–15 stycznia 2027. Brakuje dwóch dni, które API podaje bez numeru posiedzenia (25 kwietnia i 6 sierpnia 2025), i treści interpelacji, która jeszcze się pobiera.
- **Braki godzin nie przeszkadzają.** 26 wypowiedzi nie ma w API żadnej godziny, a 25 ma błędny koniec (wcześniejszy niż początek), który zapisujemy jako nieznany. Dzień i kolejność są znane zawsze, więc cytaty działają. Te rekordy trzeba pominąć tylko przy liczeniu czasu trwania.
- **Źródło ma błędy, a nasz parser kilka własnych.** Posiedzenie 11 miało w nagłówkach złą kadencję (obsłużone), a 13 numerów druków dodatkowych należy w API do dwóch różnych dokumentów, więc po jednym z pary pomijamy. 7 z 53 451 stron jest źle rozebranych: w 5 w tekście zostaje okrzyk z sali lub nagranie, w 2 sklejają się słowa. Cytat z takiej strony może przypisać mówcy cudze słowa, więc poprawka musi wejść przed M3.

### Długość i fragmenty

- **Krótkie fragmenty to głównie słowa marszałka.** Z 6007 fragmentów krótszych niż 50 znaków 4763 (79%) to wejścia marszałków, np. „Dziękuję bardzo.”. Rzadko odpowiadają na jakiekolwiek pytanie, a ranking premiujący krótkie teksty potrafi wynieść je na górę (tak wyszło w małej próbie z nazwiskami). W M2 mierzymy wariant, który je pomija, i dodajemy do złotego zbioru pytania z nazwiskiem.
- **Większość wypowiedzi mieści się w jednym fragmencie, ale większość fragmentów pochodzi z tych podzielonych.** Jeden fragment ma 31 113 wypowiedzi (58%), a pozostałe 22 120 daje 72% wszystkich fragmentów. Jedna długa wypowiedź może zająć kilka miejsc w pierwszej dziesiątce, więc recall@10 liczymy po różnych wypowiedziach, a nie po fragmentach.
- **Rozmiar fragmentu ma znaczenie tylko dla części wypowiedzi.** 63% wypowiedzi ma do 1500 znaków, więc różnicę między dużymi rozmiarami pokażą tylko pytania o te dłuższe i złoty zbiór musi je zawierać. Rekord to 79 404 znaki (program rządu, 12 grudnia 2023), dlatego wariant „cała wypowiedź” potrzebuje górnego limitu.

### Mówcy i kluby

- **Mówcy bez identyfikatora to głównie rząd.** 1597 z 1792 takich wypowiedzi to ministrowie i wiceministrowie, więc filtr osoby musi szukać także po nazwisku. Wyjątkiem jest dwoje posłów, u których API gubi identyfikator: Urszula Zielińska (34 wypowiedzi) i Marcin Kulasek (1). Trzeba go dopisać ręcznie, inaczej te wypowiedzi wypadną z filtrów po pośle i klubie.
- **Zbiór nie jest zdominowany przez kilka osób.** Dziesięciu najczęstszych mówców to 16,9% wypowiedzi wygłoszonych. Limit wyników na mówcę ma sens dopiero wtedy, gdy M2 pokaże, że jedna osoba zajmuje całą pierwszą dziesiątkę.
- **Podpis cytatu trzeba brać z fragmentu, a nie z wypowiedzi.** W 4670 wypowiedziach (8,8%) odzywa się więcej niż jedna osoba, ale jej słowa są zawsze w osobnych fragmentach z własnym podpisem, więc cytat da się przypisać poprawnie.
- **Tekstów niewygłoszonych szybko przybywa.** W 2024 r. było ich 2,4%, w 2026 r. już 20,1% wypowiedzi (przyczyny nie znamy). Cytat z nich potrzebuje dopisku „tekst niewygłoszony”, a pytania o to, kto zabierał głos, muszą je pomijać.
- **Filtr klubu wymaga ustaleń przed M2.** Klub z dnia wypowiedzi znamy dla każdej wypowiedzi z identyfikatorem posła. Brakuje pełnych nazw klubów (w bazie są same skróty) i decyzji, czy łączyć skróty wyglądające na ten sam klub po zmianie nazwy (np. `PSL` i `PSL-TD`) oraz czy filtr obejmuje posłów mówiących w imieniu rządu (1686 wypowiedzi).

### Głosowania

- **Nie każdy zapis głosu to „za” lub „przeciw”.** `PRESENT` występuje tylko w 61 sprawdzeniach kworum, a `VOTE_VALID` tylko w 10 wyborach osób (`ON_LIST`). `ABSENT` znaczy „nie wziął udziału w głosowaniu”, a nie „nie było go na sali”. Wyników kandydatów nie ma w bazie, choć są w pobranych plikach, więc przed M4 trzeba je wczytać albo odmawiać odpowiedzi.
- **Druk to zwykle kilka głosowań.** Z drukiem jest powiązanych 5379 z 5814 głosowań (92,5%), a 1820 z 2980 głosowanych druków ma więcej niż jedno głosowanie (najwięcej 150). Narzędzie w M4 musi więc zwracać listę i odróżniać poprawki od głosowania nad całością.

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
