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
Kolumny głosowań, głosów, druków i posłów sprawdziłem na prawdziwych odpowiedziach API (głosowania posiedzenia 69, druk 3138, lista posłów), zanim migracja 001 trafiła do `main`. Potwierdziło się, że każdy głos ma klub, na którym opiera się historia klubów. Dodałem `majority_votes`, `present` i `associated_prints`. Głosowanie nie ma pola z drukami, więc numery druków bierzemy z tytułu. Daty z API nie mają strefy czasowej i traktujemy je jako czas warszawski. Nie widziałem jeszcze głosowania na listę (`ON_LIST`, `VOTE_VALID`). Embeddingi dojdą w M2, gdy znany będzie wymiar wektora.

## 2026-12-19 — Historia klubów: jak liczymy okresy
Klub posła w danym dniu to klub z jego ostatniego głosu tego dnia. Liczy się dzień warszawski, więc głos o 00:30 należy do nowego dnia. Kolejne dni w tym samym klubie tworzą jeden okres. Zmiana dostaje datę pierwszego dnia głosowania w nowym klubie, bo prawdziwej daty zmiany API nie podaje, a między dwoma posiedzeniami nie da się jej ustalić.
Pierwszy okres nie ma początku: przed pierwszym głosem przyjmujemy ten sam klub. Wypowiedzi nowego posła sprzed jego pierwszego głosowania dostają więc klub z pierwszego głosu.
Lista posłów to migawka obecnych klubów, a datą migawki jest data modyfikacji `MP.json`. Migawka zmienia historię tylko wtedy, gdy jest nowsza od ostatniego głosu i wskazuje inny klub. Wtedy zmiana dostaje datę pobrania listy. Posłów nieaktywnych pomijamy, bo lista podaje dla nich nieaktualny klub (np. `Polska2050-TD`).
Głosowanie, którego nie da się zapisać w całości (nieznany poseł, głos bez klubu), pomijamy w całości. Głosowanie z brakującymi głosami fałszowałoby wyniki klubów.

## 2026-12-22 — Zasady korzystania z API Sejmu
[Regulamin API](https://api.sejm.gov.pl/sejm.html#rate_limit) dopuszcza 60 zapytań na minutę i wymaga nagłówka `User-Agent` z nazwą aplikacji i adresem kontaktowym. Dotąd wysyłaliśmy domyślny nagłówek biblioteki `httpx`. Teraz klient przedstawia się jako `sejm-explained/<wersja> (<repo>; <e-mail>)`, a adres pochodzi z `SEJM_CONTACT_EMAIL` w `.env`. Bez adresu pobieranie się nie zaczyna.
Tempo to 0,9 zapytania na sekundę (54 na minutę), z małym zapasem do limitu. `Retry-After` po odpowiedzi 429 respektujemy w całości. Wcześniej skracaliśmy go do 60 s, a test `test_long_retry_after_is_capped` tego pilnował. Zmieniłem go świadomie na `test_long_retry_after_is_respected_in_full`: dłuższa przerwa jest lepsza niż blokada.

## 2026-12-22 — Druki
Jedno zapytanie `/prints` zwraca wszystkie druki kadencji razem z dodatkowymi (opinie, oceny skutków), więc pobieramy całą listę za każdym razem i porównujemy z bazą. Zapisujemy tylko nowe i zmienione wiersze. Druku, który zniknął z listy, nie usuwamy.
Druki dodatkowe są osobnymi wierszami, żeby dało się szukać po ich tytułach. Z numerów usuwamy białe znaki („389 -001”), bo inaczej nie pasowałyby do odwołań.
API nadało 13 numerów dwóm różnym dokumentom (stan na 2026-12-22). Klucz to `(kadencja, numer)`, więc zostaje dokument, którego załącznik ma nazwę zgodną z numerem, a gdy to nie rozstrzyga, ten z wcześniejszą datą zmiany. Pominięte 13 tytułów opinii trafia do logu `make load`. 7 z nich ma w nazwie pliku inny, wolny numer i dałoby się je odzyskać, ale wolę nie nadawać numerów, których API nie podaje: cytat musi się zgadzać ze źródłem.

## 2026-12-22 — Podział na fragmenty
Fragment ma najwyżej 1500 znaków, a następny powtarza ostatnie zdania poprzedniego (do 200 znaków, co najmniej jedno zdanie, jeśli się mieści). Symulacja na 13 posiedzeniach: 900/150 dawało ok. 32,9 tys. fragmentów, 1500/200 ok. 21,7 tys., 2000/300 ok. 18,4 tys. Wybrałem środkowy wariant na oko, rozstrzygnie pomiar w M2. Liczymy znaki, a nie tokeny, bo model embeddingów nie jest jeszcze wybrany.
Tniemy między zdaniami, bo akapity bywają dłuższe niż 1500 znaków (516 przypadków), a zdanie tylko raz. Tekst fragmentu to zawsze dosłowny wycinek źródła, co przyda się do sprawdzania cytatów w M3. Znane ograniczenie: „r.” przed wielką literą traktujemy jako koniec zdania, bo zwykle nim jest, ale „w 2025 r. Rada…” też zostanie rozcięte.
Fragment nigdy nie łączy słów dwóch osób. Wtrącenia marszałka też są w indeksie, bo bywają ważne, chociaż większość to „Dziękuję bardzo”. Jeśli zaśmiecą wyniki, odfiltrujemy je w M2. W `chunk_source` mają puste `mp_id`, funkcję i klub, bo te dane opisują głównego mówcę wypowiedzi.
Fragmenty wiążemy z wypowiedzią, a nie z segmentem, bo `make load` kasuje i wstawia segmenty od nowa. Niezmienione wiersze zostają nietknięte. Do ustalenia w M2: embedding powinien zależeć od tekstu (np. skrótu tekstu i modelu), a nie od klucza fragmentu, bo po poprawce w stenogramie pod tym samym kluczem może być inny tekst.
Roadmapa zalicza podział na fragmenty do części pisanych ręcznie. Tym razem świadomie oddałem go modelom: testy napisał Claude Opus, kod Gemini (Antigravity).

## 2026-12-23 — Interpelacje
JSON z API ma tylko tytuł, autorów, adresatów i daty. Treść to osobny HTML dla każdej interpelacji i odpowiedzi. Na 21 988 interpelacji jest 22 210 właściwych odpowiedzi, z czego tylko 3850 ma tekst w HTML, a 18 360 to wyłącznie PDF. Pobieramy cały dostępny HTML, a przy odpowiedziach w PDF zapisujemy tylko, kto i kiedy odpowiedział.
Listę pobieramy za każdym razem w całości (22 zapytania po 1000 pozycji) i zapisujemy dopiero wtedy, gdy jest kompletna. API umie zwrócić same zmiany (`modifiedSince`), ale pełna lista jest tania i nie wymaga pamiętania daty ostatniego przebiegu. Odpowiedź pobieramy ponownie, gdy jej `lastModified` jest nowsze niż plik. Treść pytania pobieramy raz, bo `lastModified` interpelacji zmienia się przy każdej odpowiedzi. Znane ograniczenie: późniejszej poprawki w treści pytania nie zauważymy.
Do cache trafia tylko strona z nagłówkiem i numerem właściwej interpelacji. Bez tego komunikat o przerwie technicznej z kodem 200 zostałby tam na zawsze. Ta reguła doszła po recenzji, więc atrapy w testach pobierania dostały nagłówek `<h1>`; asercje sprawdzają to samo.
Zapisanego tekstu nigdy nie kasuje brak pliku, plik uszkodzony ani pusta strona. Klucz odpowiedzi jest unikalny w kadencji: gdyby API podało ten sam przy dwóch interpelacjach, druga jest pomijana i zgłaszana, a reszta się wczytuje.
Adresatów bierzemy z pola `to`, bo `recipientDetails` w 148 przypadkach ma inną zawartość. Klub autora to klub z dnia wpływu (widok `interpellation_author_club`). Fragmentów do wyszukiwania jeszcze nie ma, bo tabela `chunk` jest związana z wypowiedziami.
Znane ograniczenia parsera: lista numerowana wewnątrz komórki tabeli traci numery, a punkt listy, który zaczyna się od razu tabelą lub podlistą, nie dostaje swojego numeru. W 61 sprawdzonych stronach nic takiego nie wystąpiło.
Testy napisał Claude Opus, kod Gemini (Antigravity), poprawki po recenzji Claude Opus.

## 2026-12-23 — Raport o danych
`make report` tylko czyta bazę i wypisuje tabele w Markdownie. `docs/dane.md` piszę ręcznie: wklejam tabele i dodaję wnioski, żeby ponowne uruchomienie nie nadpisało mojego tekstu. Raport nie zawiera daty, więc te same dane dają ten sam tekst i widać, co się zmieniło po kolejnym pobraniu.
Każdy dziwny rekord ma obok liczby pierwszy przykład (`posiedzenie/dzień/nr`), żeby dało się go od razu sprawdzić. Długość liczymy w znakach, bez wtrąceń z sali, ale ze słowami marszałka wewnątrz wypowiedzi (ok. 0,4% znaków).
PRD wyklucza rankingi posłów. Tabela „Najczęściej zabierający głos” zostaje jako świadomy wyjątek: opisuje, z czyich wypowiedzi składa się zbiór, a nie ocenia aktywności. Liczy tylko wystąpienia wygłoszone (decyzja z 2026-12-06) i ma dopisek, czego nie mierzy.
Po recenzji etykiety mówią dokładnie, co liczą. Trzy rzeczy warto pamiętać przy wnioskach: „wczytane dni” to nie wszystkie dni posiedzeń; osoby bez znanego klubu to głównie byli posłowie występujący jako ministrowie; dwoje obecnych posłów (Urszula Zielińska, Marcin Kulasek) ma część wypowiedzi bez identyfikatora w API, więc liczą się tam jako mówcy bez identyfikatora. Interpelacji jeszcze nie ma, dojdą po pobraniu ich treści.
Testy napisał Claude Opus, kod Gemini (Antigravity).

## 2026-12-27 — Zła kadencja w nagłówku posiedzenia 11
Wszystkie 719 stron posiedzenia 11 (8, 9 i 15 maja 2024) ma w nagłówku „11. kadencja” zamiast 10, więc parser odrzucał całe posiedzenie. Kadencji z nagłówka już nie porównujemy, bierzemy ją z adresu. Numer posiedzenia i data nadal muszą się zgadzać, a to wystarcza, żeby wykryć pomyloną stronę.

## 2026-12-27 — Wnioski w raporcie o danych
Wnioski w `docs/dane.md` miałem pisać ręcznie. Tym razem przygotowały je trzy subagenty Claude (kompletność i głosowania, długość i fragmenty, mówcy i kluby) na podstawie zapytań do bazy, a ja je przeczytałem i zaakceptowałem.

## 2026-12-27 — Resztki po parserze i brakujące druki w głosowaniach
Test na pełnych danych wskazał 7 źle rozebranych stron. Okrzyk bez nawiasu zamykającego rozpoznajemy teraz także przy „Głos z sali” i wtedy, gdy po „...” zdanie biegnie dalej małą literą. Nagranie odtwarzane z mównicy może mieć kilka akapitów i jest jednym wtrąceniem, ale tylko przy słowach „odtwarza nagranie” i tylko gdy nawias naprawdę się zamyka. W innych przypadkach tekst zostaje przy mówcy, bo gorzej byłoby wyciąć jego słowa.
Wzorzec numeru druku nie znał form „Druk” i „druków”, więc 44 głosowania miały za mało powiązanych druków (3 nie miały żadnego). Porównanie wyników przed zmianą i po niej na wszystkich stronach pokazało różnice tylko na 9 stronach i w tych 44 głosowaniach. Znane ograniczenie: zakresu „druków nr od 97 do 103” (jedno głosowanie) nadal nie czytamy.

## 2026-12-27 — Odświeżanie posłów i wersje plików
`make fetch-mps` (także w `make fetch-all`) pobiera listę posłów i klubów. Gdy lista posłów, klubów albo druków różni się od ostatniej wersji, spakowana kopia trafia do `versions/{MP|clubs|prints}/{data}.json.gz`. Wersja zapisuje się przed samą listą, żeby przerwane pobieranie nie zgubiło daty zmiany. Listy interpelacji nie wersjonujemy w plikach: to 3 MB na wersję, czyli ok. 1 GB rocznie.
Zmienia to regułę migawek z 2026-12-19. Migawką jest każda wersja listy posłów, nie tylko ostatni plik, więc zmiana klubu dostaje dzień, w którym pierwszy raz ją zobaczyliśmy, i kolejne pobrania jej nie przesuwają. Między głosami migawka liczy się tylko wtedy, gdy potwierdzi ją następny głos. Gdy nowy klub widać na liście już w dniu głosu w starym klubie, zmiana dostaje dzień po tym głosie. Przy sprzeczności zawsze wygrywa głos.
Posłowie, kluby i okresy zapisują tylko różnice. Na prawdziwych danych doszło 12 nazw klubów, a drugie wczytanie nie zapisało żadnego wiersza. Nazw 5 dawnych klubów API nie podaje.
Znane ograniczenia: (1) jeśli głos zaprzeczy migawce, a dopiero kolejny ją potwierdzi, zmiana dostaje datę tego potwierdzającego głosu, więc data widoczna przed nim się przesuwa; (2) poseł, który całkiem zniknąłby z listy API, zostaje w bazie, ale nie będzie go w bazie odtworzonej od zera, a głosowania z jego udziałem zostaną tam pominięte.
Testy napisał Claude Opus, kod Gemini (Antigravity), poprawki po recenzji Claude Opus.

## 2026-12-27 — Historia zmian w bazie
Gdy wczytywanie zmienia albo usuwa wiersz w tabelach `club`, `mp`, `print`, `interpellation` lub `interpellation_reply`, poprzednia treść trafia do tabeli `row_history` (tabela, klucz, rodzaj zmiany, cały stary wiersz, czas). Robi to wyzwalacz w bazie, a nie kod wczytywania, więc żaden zapis go nie ominie, także ręczny. Nowe wiersze nie zostawiają śladu.
Wyjątek: pierwsze uzupełnienie treści interpelacji lub odpowiedzi nie jest zapisywane, jeśli nic innego się nie zmieniło. Inaczej pobranie ok. 25 tys. tekstów dałoby tyle samo pustych wpisów.
Odpowiedzi na interpelacje były dotąd kasowane i wstawiane od nowa, gdy zmieniła się choć jedna. Teraz zapisujemy tylko różnice. Pierwsza wersja porównywała odpowiedzi po miejscu na liście, ale API podaje odpowiedzi przed przedłużeniami terminu, więc każda nowa odpowiedź przesuwała przedłużenia i historia pokazywała fałszywe usunięcia (szacunkowo 140–180 interpelacji miesięcznie). Dlatego odpowiedź rozpoznajemy po kluczu z API, a przedłużenie, które klucza nie ma, po treści. Samej zmiany miejsca nie zapisujemy, a `DELETE` znaczy, że odpowiedzi nie ma już przy tej interpelacji. W `row_history` odpowiedź ma klucz `(term, num, key)`, bo jej miejsce (`seq`) może się zmienić.
Znane ograniczenia: (1) gdy jedno przedłużenie zniknie, a równocześnie dojdzie inne, historia pokaże zmianę zamiast usunięcia, a gdy naraz zmienia się i znika kilka, nie wiadomo, które wpisy dotyczą którego. Każda stara treść i tak zostaje zapisana; (2) nowa odpowiedź zwykle zmienia też `lastModified` interpelacji, więc zapisuje się również jej stary wiersz z całą treścią (ok. 4 KB); (3) historia istnieje tylko w tej bazie. Odtworzenie bazy z cache jej nie przywróci, w plikach zostają tylko wersje list posłów, klubów i druków.
Testy napisał Claude Opus, kod Gemini (Antigravity), poprawki po recenzji Claude Opus.

## 2026-12-28 — Fragmenty interpelacji i wspólny widok do wyszukiwania
Wyszukiwanie widziało tylko wypowiedzi, więc pytania o interpelacje zawsze wychodziłyby z zerem. Fragmenty pytań i odpowiedzi są teraz w osobnej tabeli `interpellation_chunk`, cięte tym samym kodem i z tym samym rozmiarem co wypowiedzi. Osobna tabela, bo `chunk` jest kluczami związana z wypowiedzią. Widok `search_source` łączy obie i nadaje każdemu fragmentowi id źródła w formacie złotego zbioru.
Pytanie i odpowiedź mają osobne id (`interpelacja:10/19937` i `odpowiedz:10/19937/DYWJ4Q`), żeby było wiadomo, czy cytujemy posła, czy ministra. Odpowiedź nie ma w widoku posła ani klubu: słowa ministra nie mogą trafić pod filtr klubu osoby, która pytała. Kluby autorów pytania to kluby z dnia wpływu.
Odpowiedź do 100 znaków ze słowem „załącz” nie dostaje fragmentów, bo tylko odsyła do PDF. Takich jest 694 z 3181 pobranych i mają 30–43 znaki, a najkrótsza prawdziwa odpowiedź ma 224, więc próg nie jest sporny. Pytań nie filtrujemy nigdy.
Odrzucone: wspólne id pytania i odpowiedzi (prostsze, ale gubi autora słów) oraz usuwanie powtórzeń. Ta sama treść bywa wysłana do nawet 19 ministerstw; najpierw zmierzymy w M2, czy to przeszkadza.
Znane ograniczenia: (1) odpowiedzi w PDF nadal nie da się wyszukać, a dwie dłuższe (4330 i 8900) tylko odsyłają do załącznika i zostały; (2) treść może zawierać dane osób prywatnych, filtr jest warunkiem publicznego demo; (3) baza nie pilnuje, że odpowiedź należy do interpelacji zapisanej przy fragmencie. Po ręcznym przeniesieniu odpowiedzi poprawia to dopiero przeliczenie fragmentów.
Recenzja znalazła lukę w testach: ani tu, ani przy wypowiedziach nie wychwyciłyby zapytania, które zmienia inną kadencję. Oba testy są wzmocnione.
Testy napisał Claude Opus, kod Gemini (Antigravity), poprawki po recenzji Claude Opus.

## 2026-12-28 — Źródła pytań q027–q050
Źródła miały być sprawdzane ręcznie. Dla q027–q050 zrobił to Claude: czytał teksty (część w całości, a długie wypowiedzi i długie listy tylko w pasujących fragmentach) i szukał w bazie pominiętych. Ryzyko: zbiór układał i sprawdzał ten sam model, więc może mieć wspólne błędy z tym, co później oceniamy. Warto ręcznie przejrzeć kilka pytań, najpierw te z długą listą (q030, q033, q043, q045).
Ze szkiców odpadł jeden z 86 kandydatów, a doszło 61 źródeł, głównie w q030 i q033, gdzie szkic podawał tylko przykłady. Szukanie było po słowach, więc tekst mówiący o sprawie zupełnie innymi słowami mógł zostać pominięty. Interpelacje sprawdzone w stanie bazy z tego dnia, przed końcem pobierania.

## 2026-12-28 — Pomiar wyszukiwania (`make eval-search`)
Skrypt mierzy dowolną funkcję `search(pytanie) -> lista id źródeł`, podaną jako `moduł:funkcja`. Dzięki temu BM25, wektory i hybryda przejdą przez ten sam pomiar. Raport nie ma daty.
Recall@k dzielimy zawsze przez liczbę wszystkich źródeł pytania, a obok wyniku podajemy najwyższy możliwy (dziś 0,830 dla recall@5 i 0,920 dla recall@10). Kilka fragmentów tego samego źródła liczy się raz i nie zajmuje kolejnych miejsc. MRR liczymy w pierwszych 10 różnych źródłach, żeby nie wygrywała metoda, która zwraca dłuższą listę.
Pytanie bez źródeł jest pomijane i wypisane pod tabelą. Błąd wyszukiwania albo pliku z pytaniami przerywa pomiar, zamiast obniżać wynik.
Odrzucone: proste wyszukiwanie jako punkt odniesienia już teraz. Bez indeksu jedno pytanie trwa 6–12 s, a indeks to krok BM25.
Znane ograniczenia: (1) wynik obejmuje 24 z 50 pytań, bo reszta nie ma źródeł; (2) id w złym formacie, np. klucz fragmentu, liczy się jako brak trafienia, bez ostrzeżenia; (3) raport nie pokazuje, że metoda zwróciła mniej niż 10 różnych źródeł; (4) `make` zamienia każdy kod błędu na 2, więc rozróżnienie 1 i 2 widać tylko przy uruchomieniu modułu wprost.
Testy napisał Claude Opus, kod Gemini (Antigravity), poprawki po recenzji Claude Opus.
