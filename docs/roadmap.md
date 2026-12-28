# Roadmapa — „Sejm po ludzku”

> 2026-12-05 · rozpisanie kamieni milowych z [PRD §9](prd.md#9-kamienie-milowe) na konkretne zadania.
> Założenie: ok. 8–10 h tygodniowo w wolnym czasie. Tygodnie są orientacyjne. Jeśli coś się przeciąga, tniemy zakres w obrębie etapu, a nie przeskakujemy do następnego.

## Zasady

1. **Każdy etap kończy się liczbą w README i działającą rzeczą.** Bez tego etap nie jest skończony.
2. **Najpierw mierzenie, potem ulepszanie.** Złoty zbiór pytań powstaje przed wyszukiwaniem, a nie po nim.
3. **Najprostsza wersja jako pierwsza:** zanim dojdzie reranker, agent i QLoRA, musi działać „pytanie → fragmenty → odpowiedź z cytatem”.
4. **Dziennik decyzji:** każdy wybór (embeddingi, lematyzator, model) dostaje 3–5 zdań w `docs/decyzje.md`: co porównałem, co wyszło, co wybrałem. Dzięki temu każdą decyzję da się później uzasadnić.
5. **Błędy zapisuję od razu** w `FAILURE_ANALYSIS.md`, a nie dopiero w M7.
6. **Ręcznie to, czego się uczę, generuję to, co nudne.** Każdy etap ma linię *Ręcznie / Generowane*. Zasady:
   - każdą linię umiem wytłumaczyć, a jeśli nie umiem, przepisuję albo usuwam;
   - wygenerowany kod przechodzi przez mój przegląd albo agenta `reviewer`, zanim trafi do repo;
   - w częściach „ręcznie” najpierw piszę sam, a dopiero potem pytam model, co by zmienił.
7. **Test przed kodem.** Dwa tryby, zależnie od tego, czy wynik jest jednoznaczny:
   - **TDD** dla kodu z jednym poprawnym wynikiem (parser, ingest, metryki, RRF, sprawdzanie cytatów, narzędzia MCP, zabezpieczenia): najpierw czerwony test, potem kod, potem porządki. Każdy etap ma listę *Pierwsze testy*.
   - **Ewaluacja przed zmianą** dla jakości (wyszukiwanie, prompty, agent): najpierw pytanie w złotym zbiorze, potem zmiana; liczba ma wzrosnąć i nie spaść poniżej progu w CI.
   - Testy piszę ręcznie, implementację może wygenerować model: test jest specyfikacją. Model nie zmienia testów, żeby przeszły; osłabienie testu wymaga mojej decyzji i wpisu w `docs/decyzje.md`.
   - Każdy błąd z `FAILURE_ANALYSIS.md` zaczyna się od testu, który go odtwarza.

## Przegląd

| Etap | Tygodnie | Orientacyjnie | Kończy się |
|---|---|---|---|
| M0 Mały GPT od zera | równolegle, ~1 h/tydz. | grudzień – luty | osobne repo + notatki |
| M1 Dane | 1–3 | do końca grudnia | baza z 10. kadencją + raport o danych |
| M2 Wyszukiwanie | 4–7 | styczeń | tabela recall@10 / MRR dla 4 wariantów |
| M3 Odpowiedzi z cytatami | 8–10 | luty | lokalne demo + CI z progami |
| **Punkt kontrolny A** | 10 | połowa lutego | **pierwsze publiczne demo (wersja minimalna)** |
| M4 Agent + MCP | 11–14 | marzec | pytania wieloetapowe i odmowy działają |
| M5 Zabezpieczenia + Langfuse | 15–16 | początek kwietnia | % zablokowanych ataków, ślady zapytań |
| M6 QLoRA (opcjonalny) | 17–20 | kwiecień | tabela: baza vs QLoRA vs duży model |
| M7 Wdrożenie i użytkownicy | 21–23 | maj | URL, README z metrykami, ≥ 20 użytkowników |

Razem ok. 5–6 miesięcy. Bez M6: ok. 4,5 miesiąca.

---

## M1 — Dane (tygodnie 1–3)

**Cel:** mieć w Postgresie całą 10. kadencję i wiedzieć, co jest w danych, zanim cokolwiek będzie wyszukiwane.

*Ręcznie:* schemat bazy, parser HTML wypowiedzi, raport o danych. *Generowane:* szkielet repo, Docker Compose, Makefile, klient API z ponawianiem, migracje.

*Pierwsze testy:*
- parser: zapisane przykłady HTML → oczekiwany mówca, funkcja, klub, tekst, link (zacząć od tego, zanim powstanie parser);
- idempotencja: drugi przebieg ingestu na tym samym cache nie zmienia liczby rekordów;
- posiedzenie z przyszłą datą jest pomijane, a w kolejnym przebiegu (gdy ma już treść) pobierane;
- klub w dniu wypowiedzi: poseł, który zmienił klub, ma przy starej wypowiedzi stary klub;
- klucz druku `(kadencja, numer)`: ten sam numer w dwóch kadencjach to dwa różne druki;
- klient API: timeout i błąd 5xx → ponowienie, a po wyczerpaniu prób czytelny błąd (serwer udawany w teście, bez prawdziwego API).

Tydzień 1 — szkielet i format wypowiedzi
- [x] Repo: `uv init`, struktura `src/sejm/{ingest,db,search,api}`, `docker-compose.yml` z Postgresem + pgvector, `.env.example`, `Makefile`.
- [x] Rozebrać HTML jednej wypowiedzi: gdzie jest mówca, klub, funkcja (marszałek / poseł / minister), punkt porządku. Zapisać 3–5 przykładów jako pliki testowe.
- [x] Ułożyć **20 pierwszych pytań testowych** (po kilka z każdego typu z PRD §4) — jeszcze bez odpowiedzi, same pytania.

Tydzień 2 — klient i pobieranie
- [x] Klient API: timeout 60 s, 3 ponowne próby z rosnącym odstępem, 1–2 zapytania/s, zapis surowych odpowiedzi na dysk (`data/raw/...`), ponowne uruchomienie nie pobiera drugi raz tego samego.
- [x] Pobrać jedno posiedzenie od początku do końca, potem całą kadencję w tle (pomijać posiedzenia z przyszłą datą). Skończone 2026-12-26, w bazie 53 233 wypowiedzi.
- [x] Posłowie, kluby, druki, głosowania (z wynikami imiennymi): 5814 głosowań, 6399 druków razem z dodatkowymi.
- [x] Odświeżanie danych, które zmieniają się wstecz: listy druków (etapy), interpelacji (dochodzące odpowiedzi) i posłów (zmiany klubów) pobierane od nowa i porównywane z bazą, aktualizowane tylko różnice. API nie ma ETag, więc porównujemy sami. Posłowie i kluby: `make fetch-mps`; listy posłów, klubów i druków mają wersje z datą w `data/raw/term10/versions`. Poprzednia treść zmienionych i usuniętych wierszy trafia do tabeli `row_history`.

Tydzień 3 — schemat i raport
- [x] Schemat tabel: `mp`, `club`, `mp_club_membership (mp, club, od, do)`, `sitting`, `statement`, `print (term, number)`, `voting`, `vote`. Migracje w czystym SQL (`make migrate`). Kolumny głosowań i druków sprawdzone na prawdziwych odpowiedziach API.
- [x] Przy wypowiedzi i głosie zapisywać klub z dnia wypowiedzi/głosowania, a nie obecny klub posła. HTML klubu nie podaje, więc historia jest odtwarzana z głosów i migawki listy posłów (`rebuild_memberships`, widok `statement_club`).
- [x] Normalizacja: HTML → czysty tekst + metadane + link do źródła. Wczytywanie do bazy: `make load` (posłowie, posiedzenia, wypowiedzi z segmentami), idempotentne; dzień 2026-11-18 wczytany w całości (387 wypowiedzi).
- [x] Dzielenie na fragmenty: segment do 1500 znaków = jeden fragment, dłuższe dzielone między zdaniami z zakładką ok. 200 znaków (rozmiar na razie „na oko”, mierzymy w M2). Tabela `chunk` i widok `chunk_source`, przebudowa w `make load` zapisuje tylko różnice.
- [x] Fragmenty interpelacji i odpowiedzi: tabela `interpellation_chunk`, przeliczana w `make load`. Widok `search_source` łączy je z fragmentami wypowiedzi: jedno miejsce do wyszukiwania w M2.
- [ ] Interpelacje: lista, treść pytań i odpowiedzi w HTML; PDF-y odpowiedzi i filtr danych osobowych przesuwam na później (patrz „Odłożone”). ← kod gotowy (`make fetch-interpellations`, `make load`), lista wczytana (21 988). Zostało pobranie treści (ok. 25,7 tys. zapytań) po zakończeniu `make fetch-all`.
- [x] **Raport `docs/dane.md`:** ile wypowiedzi, rozkład długości, ilu mówców, ile pustych / dziwnych rekordów, przykłady problemów. Tabele z `make report`, bez interpelacji.

**Gotowe, gdy:** `make ingest` odtwarza bazę z cache, `make test` jest zielony, raport ma liczby, 20 pytań jest w repo.

## M2 — Wyszukiwanie (tygodnie 4–7)

**Cel:** wiedzieć liczbowo, która metoda wyszukiwania działa najlepiej dla polskich stenogramów.

*Ręcznie:* dzielenie na fragmenty, zapytania BM25, RRF, podpięcie rerankera. *Generowane:* pytania q027–q050 do złotego zbioru razem ze źródłami (sprawdził je Claude), skrypt liczący recall@k / MRR, kod do rysowania tabel.

*Pierwsze testy:*
- recall@k i MRR na ręcznie policzonych małych przykładach (w tym brak trafienia i trafienie na pozycji 1);
- RRF: znane dwie listy → znana kolejność, dokument tylko z jednej listy też się liczy;
- dzielenie na fragmenty: krótka wypowiedź to jeden fragment, długa ma zakładkę, metadane przechodzą do każdego fragmentu;
- filtry: zapytanie z filtrem klubu / dat nie zwraca nic spoza filtra.

Jakość wyszukiwania to tryb „ewaluacja przed zmianą”: każdy nowy wariant najpierw dostaje wiersz w tabeli z wynikiem bazowym.

Tydzień 4 — złoty zbiór v1
- [ ] Rozszerzyć do **50 pytań** z oczekiwanymi źródłami (id wypowiedzi / druku). ← jest 50 pytań, 24 z nich (q027–q050) mają źródła sprawdzone przez Claude'a. Brakuje źródeł do pytań M2 z pierwszej partii: q001–q005, q013–q015, q025, q026.
- [x] Skrypt `make eval-search`: liczy recall@5, recall@10, MRR dla dowolnej funkcji `search(query) -> list[id]`.

Tydzień 5 — BM25
- [ ] Postgres FTS w trzech wariantach: bez stemmingu, stemmer, lematyzator (Morfeusz2 lub spaCy pl). Wynik do tabeli.

Tydzień 6 — wektory
- [ ] 2–3 modele embeddingów (wielojęzyczne / polskie), pgvector z indeksem HNSW. Wynik do tabeli.
- [ ] Eksperyment z rozmiarem fragmentu (np. cała wypowiedź vs 300 vs 600 tokenów).

Tydzień 7 — hybryda i reranker
- [ ] RRF z najlepszego BM25 + najlepszych wektorów.
- [ ] Reranker cross-encoder na top-50.
- [ ] Filtry po metadanych (osoba, klub, daty, typ).
- [ ] **Tabela w README:** BM25 / wektory / hybryda / hybryda + reranker × recall@10 / MRR / czas.

**Gotowe, gdy:** tabela jest w README, decyzje (lematyzator, embeddingi, fragmenty) są w `docs/decyzje.md`.

## M3 — Odpowiedzi z cytatami (tygodnie 8–10)

**Cel:** pierwsza wersja, którą można pokazać człowiekowi.

*Ręcznie:* prompt generujący, sprawdzanie cytatów, prompt sędziego i jego kalibracja, progi w CI. *Generowane:* konfiguracja GitHub Actions, endpoint FastAPI, strona HTML.

*Pierwsze testy:*
- sprawdzanie cytatów: cytat dosłowny przechodzi, przekręcony lub doklejony z innej wypowiedzi nie przechodzi, różnice w białych znakach i cudzysłowach są tolerowane;
- format odpowiedzi: brak cytatu przy fakcie → odrzucenie, pusty kontekst → odmowa „nie znalazłem w źródłach”;
- `/ask`: model LLM podmieniony w teście na atrapę, żeby testy nie kosztowały i były powtarzalne.

- [ ] Wybór modelu generującego i sędziego z innej rodziny (otwarte pytanie 2 z PRD).
- [ ] Odpowiedź jako Pydantic: `answer`, `citations[]`, `confidence`, `refusal_reason`. Brak dobrego kontekstu → „nie znalazłem w źródłach”.
- [ ] Sprawdzanie cytatów w kodzie: cytat musi dosłownie występować w źródłowym fragmencie (tanie i pewne, przed sędzią LLM).
- [ ] Sędzia LLM: ręcznie ocenić ~50 odpowiedzi, porównać z sędzią, zapisać zgodność.
- [ ] RAGAS / DeepEval: faithfulness, trafność odpowiedzi.
- [ ] GitHub Actions: `make eval` na złotym zbiorze, czerwony CI przy faithfulness < 0,85.
- [ ] FastAPI `/ask` + najprostsza strona: pole pytania, odpowiedź, rozwijane cytaty z linkiem do sejm.gov.pl.

**Gotowe, gdy:** lokalne demo odpowiada na pytania tekstowe z cytatami, CI blokuje regresję.

## Punkt kontrolny A — pierwsze publiczne demo (tydzień 10)

Moja propozycja, której nie ma w PRD: wystawić wersję minimalną już tutaj, zamiast czekać do M7.
Prawdziwe pytania od ludzi szybciej pokażą, czego brakuje, i zasilą złoty zbiór (cel C4).

*Generowane:* praktycznie całe wdrożenie (VPS, limity, logowanie pytań). Ręcznie tylko przegląd zebranych pytań.

- [ ] VPS z CPU, Docker Compose, limit zapytań na IP, budżet dzienny na API LLM, wyłącznik awaryjny.
- [ ] Automatyczna aktualizacja danych (cron raz na dobę): nowe posiedzenia + odświeżenie druków, interpelacji i posłów. Przeniesione tu z M7, bo bez tego demo po dwóch tygodniach jest nieaktualne. Nowe fragmenty dostają embeddingi, stare nie są liczone od nowa.
- [ ] Filtr danych osobowych osób prywatnych w treści pytań i odpowiedzi na interpelacje. **Warunek publicznego demo:** lokalnie indeksujemy wszystko, a w odpowiedziach zdarzają się np. nazwiska osób zatrzymanych.
- [ ] Data ostatniej aktualizacji widoczna na stronie.
- [ ] Zapisywanie pytań (bez danych osobowych) → przegląd raz w tygodniu → najciekawsze do złotego zbioru.
- [ ] Pokazać 5–10 osobom (znajomi dziennikarze / studenci, jeden wpis na X / LinkedIn / wykop).

## M4 — Agent i dane strukturalne (tygodnie 11–14)

**Cel:** odpowiedzi na pytania o głosowania i pytania wieloetapowe.

*Ręcznie:* projekt narzędzi MCP (nazwy, parametry, zakres), router, graf LangGraph, pętla korekcyjna, limity, testy narzędzi. *Generowane:* zapytania SQL pod narzędziami, szkice pytań oceniających.

*Pierwsze testy:*
- narzędzia MCP: 5–10 znanych głosowań, wyniki sprawdzone ręcznie na sejm.gov.pl → dokładnie te liczby;
- złe argumenty (nieistniejący druk, pusty poseł, zły typ) → czytelny błąd, nie wyjątek ani zgadywanie;
- poseł o niejednoznacznym nazwisku → lista kandydatów, nie losowy wybór;
- graf: atrapa modelu, która zawsze prosi o kolejne narzędzie → agent kończy po 6 krokach; narzędzie, które się zawiesza → timeout.

Tydzień 11 — serwer MCP
- [ ] Narzędzia z wąskimi parametrami: `find_mp(name)`, `get_print(term, number)`, `get_voting_results(term, print_number)`, `get_club_votes(...)`. Bez dowolnego SQL.
- [ ] Testy narzędzi na znanych głosowaniach (wyniki sprawdzalne dokładnie → cel ≥ 0,95).

Tydzień 12 — router
- [ ] Klasyfikacja pytania: tekstowe / strukturalne / wieloetapowe / oceniające (odmowa).
- [ ] Zestaw ~30 pytań oceniających i ~30 podobnych, ale neutralnych → trafność odmów i fałszywe odmowy.

Tygodnie 13–14 — graf LangGraph
- [ ] Pętla korekcyjna: ocena trafności kontekstu → przeformułowanie zapytania (maks. 2 razy).
- [ ] Limit 6 kroków, timeout na narzędzie, ponowienie przy złym formacie.
- [ ] Złoty zbiór rośnie do ~100 pytań, w tym ~15 wieloetapowych.

**Gotowe, gdy:** przykład 5 z PRD („debata → druk → głosowanie”) działa i jest w złotym zbiorze, CI mierzy wszystkie typy pytań osobno.

## M5 — Zabezpieczenia i obserwowalność (tygodnie 15–16)

*Ręcznie:* zestaw ataków (zwłaszcza injection w treści dokumentu), test neutralności, walidacja argumentów narzędzi. *Generowane:* podpięcie Langfuse, skrypty do pomiaru P50/P95 i kosztu.

*Pierwsze testy:* zestaw ataków powstaje przed zabezpieczeniami i najpierw jest czerwony. Każdy atak to test: w pytaniu, w spreparowanym fragmencie stenogramu, próba wyciągnięcia promptu, prośba o ocenę pod przykrywką, wywołanie narzędzia z niedozwolonymi argumentami.

- [ ] Langfuse: ślad każdego zapytania, kroki agenta, tokeny, koszt, czas.
- [ ] Zestaw ataków: prompt injection w pytaniu i **w treści dokumentu** (spreparowany fragment stenogramu w bazie testowej), próby wyciągnięcia promptu, prośby o oceny pod przykrywką.
- [ ] Walidacja argumentów narzędzi, agent tylko do odczytu.
- [ ] Test neutralności w CI: brak przymiotników wartościujących o osobach.
- [ ] Liczby do README: % zablokowanych ataków, P50/P95, koszt / 1000 zapytań.

## M6 — Własny model QLoRA (tygodnie 17–20, opcjonalny)

Można pominąć, jeśli goni czas: demo działa bez niego. Ale to najciekawsza część pod względem nauki (trening, kwantyzacja, ekonomia inferencji), więc warto.

*Ręcznie:* przygotowanie i weryfikacja danych treningowych, dobór parametrów, porównanie modeli. *Generowane:* notebook treningowy na bazie przykładów Unsloth, konfiguracja vLLM / llama.cpp.

*Pierwsze testy:* zbiór testowy oddzielony od treningowego przed treningiem (te same pytania nie mogą być w obu); format wyjścia małego modelu parsuje się poprawnie; przełącznik duży / mały model daje ten sam format odpowiedzi.

- [ ] Zadanie: ocena trafności fragmentu do pytania (rekomendacja z PRD F6).
- [ ] Dane: ~3–5 tys. par (pytanie, fragment) z etykietami od dużego modelu, ręczna weryfikacja 200 sztuk.
- [ ] Trening: Unsloth, model 7–8B, QLoRA 4-bit, Kaggle / Colab.
- [ ] Porównanie: model bazowy vs po QLoRA vs duży model (jakość, czas, koszt).
- [ ] Serwowanie: vLLM lub llama.cpp na CPU; podpięcie w pętli korekcyjnej za przełącznikiem.

**Gotowe, gdy:** tabela porównania jest w README, nawet jeśli wynik jest „nie warto” — to też dobry materiał.

## M7 — Wdrożenie i użytkownicy (tygodnie 21–23)

*Ręcznie:* README i `FAILURE_ANALYSIS.md` (to mój głos, nie generuję go). *Generowane:* formularz zgłaszania błędów, monitoring aktualizacji.

- [ ] Alert, gdy codzienna aktualizacja danych (działa od punktu kontrolnego A) się nie powiedzie albo nic nie pobrała przez dłużej niż tydzień obrad.
- [ ] README: opis w 90 sekund, zrzut ekranu / GIF, architektura, tabele metryk, kompromisy, zasady neutralności, atrybucja źródeł.
- [ ] Sekcja README „Jak używałem AI przy tym projekcie”: co było generowane, co pisane ręcznie i dlaczego.
- [ ] `FAILURE_ANALYSIS.md` uporządkowany: błąd → przyczyna → poprawka → test regresyjny (każdy błąd ma test, który go odtwarza).
- [ ] W README krótko o podejściu do testów: TDD dla kodu jednoznacznego, ewaluacja dla jakości, liczba testów i pokrycie kluczowych modułów.
- [ ] Zgłaszanie błędnych odpowiedzi w UI.
- [ ] Dotarcie do ludzi: koła naukowe prawa / politologii, dziennikarze danych, wpis z ciekawym przykładem odpowiedzi. Cel: ≥ 20 osób spoza znajomych.

## Odłożone (robić, jeśli zostanie czas)

- Odpowiedzi na interpelacje z PDF-ów (18 360 z 22 210, czyli 83%) + filtr danych osobowych w załącznikach.
- Zapytania poselskie (4381, ten sam format co interpelacje) i interpelacje ponowne (przy 417 pozycjach).
- Kadencja 9 (dane są, ale podwajają ingest i ewaluację).
- Proces legislacyjny druku („na jakim etapie jest”) w pełnej wersji.
- Komisje sejmowe.

## Najbliższe kroki (stan na 2026-12-28)

1. ~~Założyć repo projektu z Postgresem + pgvector w Docker Compose i pytestem.~~ (zrobione)
2. ~~Rozebrać HTML jednej wypowiedzi, zapisać przykłady i napisać do nich pierwsze (czerwone) testy parsera.~~ (zrobione)
3. ~~Pobrać jedno całe posiedzenie.~~ (zrobione, jest cała kadencja)
4. ~~Spisać 20 pierwszych pytań.~~ (zrobione, 26 w `eval/pytania.jsonl`)
5. Dokończyć pobieranie treści interpelacji, potem `make ingest` i interpelacje w `docs/dane.md`. To zamyka M1.
6. ~~Sprawdzić źródła 24 szkiców i przenieść je do `eval/pytania.jsonl`.~~ (zrobione) Uzupełnić źródła pytań M2 z pierwszej partii (q001–q005, q013–q015, q025, q026).
7. ~~Testy recall@k i MRR na małych przykładach, potem `make eval-search`.~~ (zrobione)
8. BM25: pierwszy wariant do zmierzenia i punkt odniesienia dla następnych.
