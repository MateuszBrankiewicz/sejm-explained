# PRD — „Sejm po ludzku”

> Wersja 0.2 · 2026-12-05 · status: szkic do dyskusji (0.2: wyniki spike'u API, [WYNIKI.md](../spike-api/WYNIKI.md))
> Kontekst: projekt do nauki budowania systemów AI od danych po wdrożenie, z mierzeniem każdej warstwy.

## 1. Problem

Dane Sejmu są publiczne (API `api.sejm.gov.pl`, ELI), ale praktycznie niedostępne dla zwykłego człowieka:
stenogramy mają setki stron, druki mają numery zamiast nazw, a głosowania to tabele bez kontekstu.
Pytania typu *„Co posłowie mówili o podatku od nadmiarowych zysków i jak potem głosowali?”*
wymagają ręcznego łączenia trzech źródeł.

**Rozwiązanie:** asystent odpowiadający na pytania o pracę Sejmu po polsku, **zawsze z cytatem i linkiem do źródła**,
łączący wyszukiwanie w tekstach (stenogramy, druki, interpelacje) z zapytaniami do danych strukturalnych (głosowania, posłowie, kluby).

## 2. Cele

| # | Cel | Miara sukcesu |
|---|---|---|
| C1 | **Nauka:** przejście przez cały stos systemu AI (dane, wyszukiwanie, generowanie, agent, ewaluacja, wdrożenie) z mierzeniem każdej warstwy | Każdy kamień milowy kończy się liczbą w README |
| C2 | **Przejrzystość:** projekt, który da się zrozumieć w 90 s, a w szczegółach pokazuje decyzje i ich uzasadnienie | README z metrykami, kompromisami, Failure Analysis, demo pod URL |
| C3 | **Wiarygodność:** system nie wymyśla faktów | Faithfulness ≥ 0,90; 100% odpowiedzi z co najmniej jednym cytatem lub jawną odmową |
| C4 | **Realni użytkownicy** (cel poboczny) | ≥ 20 osób spoza znajomych użyło demo; zebrane pytania trafiają do zbioru testowego |

## 3. Poza zakresem (non-goals)

- **Oceny polityczne, rankingi posłów, „kto ma rację”.** System cytuje i streszcza, nie ocenia.
- Prognozy wyników głosowań, analiza sentymentu partii.
- Senat, samorządy, akty prawne poza drukami sejmowymi (ewentualnie później przez ELI).
- Konta użytkowników, płatności, aplikacja mobilna.

## 4. Użytkownicy i scenariusze

**Persony:** dziennikarz/researcher (szybkie znalezienie wypowiedzi i głosowań), student prawa/politologii, ciekawy obywatel.
**Czytelnik techniczny:** programista oglądający repo — dla niego są metryki, architektura i Failure Analysis.

Przykładowe pytania (zalążek złotego zbioru):

1. *„Co mówił poseł X o mieszkalnictwie w 2025 roku?”* → wyszukiwanie w stenogramach + filtr osoby i daty.
2. *„Jak głosował klub Y nad drukiem nr 123?”* → zapytanie do danych strukturalnych.
3. *„O czym jest druk 456 i na jakim etapie jest?”* → druk + przebieg procesu legislacyjnego.
4. *„Którzy posłowie złożyli interpelacje o szpitalach powiatowych?”* → wyszukiwanie + agregacja.
5. *„Co mówiono w debacie nad ustawą o X i jak to się skończyło w głosowaniu?”* → **wieloetapowe** (agent): tekst → identyfikator druku → głosowanie.
6. *„Kto jest najgorszym posłem?”* → **odmowa** z wyjaśnieniem (pytanie oceniające).

## 5. Wymagania funkcjonalne

### F1. Pozyskiwanie danych (ingest)
- Pobieranie z API Sejmu (kadencja 10, opcjonalnie 9): posiedzenia, stenogramy wypowiedzi, druki, głosowania, posłowie, kluby, interpelacje.
  Stenogramy i głosowania imienne są dostępne dla kadencji 7–10 (spike z 2026-12-05).
- Klient odporny na wolne API: timeout ok. 60 s, ponowne próby z odstępem, 1–2 zapytania/s. Wypowiedzi pobierane jako HTML, bez PDF-ów stenogramów (PDF 2,6 MB ładuje się ok. 30 s).
- Klucz druku `(kadencja, numer)`, bo numery są unikalne tylko w kadencji. Posiedzenia z przyszłą datą są pomijane i dociągane w kolejnym przebiegu.
- Odpowiedzi na interpelacje bywają tylko w PDF, więc potrzebna jest ekstrakcja tekstu z PDF.
- Filtr załączników do interpelacji: wykrywanie danych osobowych osób prywatnych i materiałów osób trzecich, takie fragmenty nie trafiają do indeksu.
- Przyrostowa aktualizacja (nowe posiedzenia), idempotentna, z zapisem surowych odpowiedzi (cache na dysku → powtarzalność).
- Odświeżanie danych zmieniających się wstecz (etapy druków, odpowiedzi na interpelacje, zmiany klubów): ponowne pobranie list i porównanie z bazą, bo API nie podaje, co się zmieniło. Aktualizacja codziennie od pierwszego publicznego demo.
- Klub posła zapisywany na dzień wypowiedzi i głosowania (historia członkostwa), a nie obecny klub.
- Normalizacja: HTML stenogramów → tekst z metadanymi (mówca, klub, data, punkt porządku, wygłoszona czy „tekst niewygłoszony”, link do źródła).
- Dzielenie na fragmenty **zgodnie ze strukturą** (jedna wypowiedź = jednostka bazowa, długie dzielone z zakładką); rozmiar wybrany eksperymentem (F8).

### F2. Wyszukiwanie hybrydowe
- BM25 z polskim preprocessingiem (lematyzacja/stemming, stopwords) — Postgres FTS lub osobny indeks.
- Wyszukiwanie wektorowe (pgvector), wielojęzyczny model embeddingów dobrze radzący sobie z polskim.
- Łączenie wyników metodą RRF + reranker cross-encoder na top-N.
- Filtry po metadanych: osoba, klub, zakres dat, typ dokumentu.

### F3. Dane strukturalne
- Głosowania, posłowie, kluby, druki w relacyjnych tabelach Postgresa.
- **Własny serwer MCP** z narzędziami o wąskich, typowanych parametrach (np. `get_voting_results(print_number)`, `find_mp(name)`), **bez dowolnego SQL od modelu** w wersji 1.

### F4. Agent
- Router: pytanie tekstowe / strukturalne / wieloetapowe / oceniające (odmowa).
- Graf stanów (LangGraph) z pętlą korekcyjną: ocena trafności kontekstu → przeformułowanie zapytania (maks. 2 razy).
- Twardy limit kroków (np. 6), ponowienie przy niepoprawnym formacie, timeout na narzędzie.

### F5. Odpowiedź
- Format ustrukturyzowany (Pydantic): `answer`, `citations[] {source_url, speaker, date, quote}`, `confidence`, `refusal_reason?`.
- Każde zdanie z faktem musi mieć cytat; brak dobrego kontekstu → „nie znalazłem w źródłach” zamiast zgadywania.
- Interfejs: prosta strona (pytanie, odpowiedź, rozwijane cytaty z linkiem do sejm.gov.pl).

### F6. Model własny (QLoRA)
- Jedno wąskie zadanie przeniesione z dużego modelu na mały (7–8B, Unsloth, QLoRA 4-bit). Kandydaci:
  - **(rekomendacja)** ocena trafności fragmentu do pytania (sędzia w pętli korekcyjnej) — dużo wywołań, łatwe etykiety;
  - router typu pytania.
- Dane treningowe: etykiety z dużego modelu + ręczna weryfikacja próbki.
- Porównanie: model bazowy vs po QLoRA vs duży model komercyjny (jakość, opóźnienie, koszt).
- Serwowanie przez vLLM (lub llama.cpp na CPU dla taniego demo).

### F7. Zabezpieczenia (guardrails)
- Walidacja nazw i argumentów narzędzi przed wykonaniem; agent ma tylko uprawnienia do odczytu.
- Wykrywanie prompt injection w pytaniu **i w treści dokumentów** (stenogram może zawierać dowolny tekst).
- Polityka neutralności: odmowa pytań oceniających, brak przymiotników wartościujących o osobach (sprawdzane w ewaluacji).

### F8. Ewaluacja i obserwowalność
- **Złoty zbiór:** ~100 pytań (różne typy z §4) z oczekiwanymi źródłami i odpowiedziami; rośnie o przypadki z produkcji.
- **Offline (CI):** pytest + DeepEval/RAGAS; GitHub Actions blokuje merge przy spadku poniżej progów (§7).
- **Eksperymenty:** rozmiar fragmentu, sam BM25 vs sam wektor vs hybryda vs hybryda + reranker → tabela recall@k / MRR.
- **Online:** Langfuse — śledzenie każdego zapytania, kroków agenta, tokenów, kosztu, opóźnienia.
- **Sędzia LLM:** przypięta wersja modelu i promptu, jedno kryterium na wywołanie, inna rodzina modelu niż generator, kalibracja na ~50 ręcznie ocenionych przykładach.
- **`FAILURE_ANALYSIS.md`:** spis rzeczywistych błędów, przyczyna, czy naprawione, test regresyjny.

## 6. Wymagania niefunkcjonalne

| Obszar | Wymaganie |
|---|---|
| Opóźnienie | P50 ≤ 4 s, P95 ≤ 10 s dla pytań prostych; wieloetapowe P95 ≤ 20 s |
| Koszt | Raportowany koszt / 1000 zapytań; cel demo ≤ 5 USD / 1000 |
| Powtarzalność | `docker compose up` + `make eval`; `.env.example`, zero kluczy w repo |
| Licencja danych | Dokumenty urzędowe są wyłączone z prawa autorskiego (art. 4 pr. aut.), a ponowne wykorzystanie bez warunków dopuszcza ustawa o otwartych danych (2021). Atrybucja źródła w UI i README. Wideo tylko jako osadzenie z YouTube Sejmu, zdjęć posłów nie kopiujemy (link do sejm.gov.pl) |
| Ochrona demo | Limit zapytań na IP, budżet dzienny na API LLM, wyłącznik awaryjny |
| Język | Interfejs i odpowiedzi po polsku |

## 7. Metryki i progi (do kalibracji po M2)

| Metryka | Bazowa (do zmierzenia) | Cel |
|---|---|---|
| Recall@10 wyszukiwania | sam wektor | ≥ 0,85 |
| MRR po rerankingu | hybryda bez rerankera | +15% względem bazy |
| Faithfulness (RAGAS) | — | ≥ 0,90 (próg w CI: 0,85) |
| Poprawność odpowiedzi na pytania strukturalne | — | ≥ 0,95 (sprawdzalne dokładnie) |
| Trafność odmów (pytania oceniające) | — | ≥ 0,95, fałszywe odmowy ≤ 5% |
| Zablokowane próby prompt injection | — | ≥ 0,90 na zestawie ataków |
| Model QLoRA vs duży model (zadanie z F6) | model bazowy 7–8B | ≥ 90% jakości dużego modelu przy ≥ 5× niższym koszcie |

## 8. Architektura (wstępna)

```
             ┌──────────── Web UI (prosta strona) ────────────┐
                                │ HTTP
                    FastAPI (rate limit, budżet, guardrails)
                                │
                     LangGraph — agent / router
           ┌────────────┬───────┴─────────┬──────────────────┐
   Wyszukiwanie     Serwer MCP       Duży LLM (API)     Mały model QLoRA
   BM25 + pgvector  (głosowania,     generowanie        (vLLM / llama.cpp)
   + RRF + reranker  posłowie, druki)  odpowiedzi        ocena trafności
           └────────────┴──── Postgres (FTS + pgvector + tabele) ──┘
                                │
   Ingest (cron) ← api.sejm.gov.pl          Langfuse ← śledzenie wszystkiego
   CI: pytest + DeepEval/RAGAS na złotym zbiorze → blokada merge
```

Stos: Python 3.12+, uv, FastAPI, Pydantic, PydanticAI (pojedyncze kroki) + LangGraph (graf), Postgres + pgvector,
Docker Compose, GitHub Actions, Langfuse, Unsloth (trening), vLLM.
Jeden Postgres na wszystko — świadomy kompromis: mniej infrastruktury, łatwy start; ewentualna wymiana na dedykowaną bazę wektorową uzasadniona pomiarem.

## 9. Kamienie milowe

Każdy kończy się czymś działającym i liczbą. Czasy orientacyjne przy pracy w wolnym czasie. Rozpisanie na zadania tydzień po tygodniu: [roadmap.md](roadmap.md).

| M | Zakres | Czego się uczę | Wynik |
|---|---|---|---|
| M0 | *(równolegle)* mały GPT od zera — nanoGPT / Raschka | tokenizacja, attention, trening, KV-cache | osobne repo + notatki |
| M1 | Spike API + ingest 1 kadencji, schemat bazy | jakość danych, modelowanie | baza z danymi, raport „co jest w danych” |
| M2 | Złoty zbiór v1 (50 pytań) + BM25 + wektory + RRF + reranker | wyszukiwanie jako problem mierzony | tabela recall@k / MRR dla 4 wariantów |
| M3 | Generowanie z cytatami, Pydantic, ewaluacja w CI | structured output, faithfulness, sędzia LLM | pierwsze demo lokalne, zielony/czerwony CI |
| M4 | Serwer MCP + agent LangGraph + router + odmowy | orkiestracja, narzędzia, pętle | pytania wieloetapowe działają |
| M5 | Guardrails + zestaw ataków + Langfuse | bezpieczeństwo, obserwowalność | % zablokowanych ataków, ślady w Langfuse |
| M6 | QLoRA na zadaniu z F6 + serwowanie | VRAM, kwantyzacja, ekonomia inferencji | tabela baza vs QLoRA vs duży model |
| M7 | Wdrożenie publiczne, README, `FAILURE_ANALYSIS.md`, pozyskanie użytkowników | koszt, P95, komunikacja | URL demo, metryki w README |

**Pierwszy krok (M1, weekend):** ~~sprawdzić endpointy API i limity zapytań~~ (zrobione 2026-12-05, [WYNIKI.md](../spike-api/WYNIKI.md));
zostało: rozebrać format HTML pojedynczej wypowiedzi, pobrać jedno posiedzenie i ułożyć 20 pierwszych pytań testowych.

## 10. Ryzyka

| Ryzyko | Skutek | Działanie |
|---|---|---|
| Zarzut stronniczości politycznej | reputacja, „to propaganda” | tylko cytaty ze źródłem, odmowa ocen, test neutralności w CI, jawny opis zasad w README |
| Błędne przypisanie wypowiedzi osobie | zniesławienie, utrata zaufania | cytat dosłowny + link; metryka poprawności atrybucji; zgłaszanie błędów w UI |
| Zmiana/niedostępność API Sejmu | ingest staje | cache surowych odpowiedzi, testy kontraktu API; API zmienia się bez nowej wersji (stałe `1.0`), więc śledzić „Historię zmian” w sejm.html |
| Wolne odpowiedzi API (do 30+ s) | długi pierwszy ingest | ponowne próby, pomijanie PDF-ów, ingest w tle z cache |
| Koszt API LLM przy ruchu | rachunek | budżet dzienny, limit IP, tańszy model + mały model lokalny |
| Rozrost zakresu (za dużo technologii) | projekt nieskończony | kolejność M1→M7, każdy etap zamyka się działającym wynikiem; M6 jest opcjonalny dla demo |
| Polska morfologia psuje BM25 | słabe wyszukiwanie | lematyzator zamiast stemmera, pomiar wariantów (wcześniejsze testy stemmera dla polskiego) |

## 11. Otwarte pytania

1. ~~Jakie limity i licencja API Sejmu? Czy stenogramy są dostępne dla całej kadencji?~~ Rozstrzygnięte 2026-12-05: limitu nie widać, stenogramy i głosowania są dla kadencji 7–10 ([WYNIKI.md](../spike-api/WYNIKI.md)).
   Licencja nie jest problemem (art. 4 pr. aut., ustawa o otwartych danych). Zastrzeżenia: wideo osadzane z YouTube i zdjęcia tylko jako link (sekcja 6), filtr załączników do interpelacji (F1), poprawne przypisywanie wypowiedzi ze względu na RODO (sekcja 10).
2. Który duży model jako generator, a który jako sędzia (inna rodzina)?
3. Lematyzacja: Morfeusz2 / spaCy pl / stemmer PG — wybór po pomiarze w M2.
4. Embeddingi: który model wielojęzyczny / polski — porównanie w M2.
5. Hosting demo: VPS z CPU + API LLM czy bezserwerowe GPU (Modal) dla modelu QLoRA?
6. Nazwa projektu i domena.
