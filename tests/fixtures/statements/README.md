Zapisane odpowiedzi HTML pojedynczych wypowiedzi (`/term10/proceedings/{nr}/{data}/transcripts/{num}`)
do testów parsera. Nazwa pliku: `t{kadencja}_p{posiedzenie}_{data}_{num}.html`.
Obok każdego pliku `.json` z oczekiwanym wynikiem parsera (format niżej). To specyfikacja: parser ma ją spełnić, a nie odwrotnie.

Pobrane 2026-12-06 z 69. posiedzenia, dzień 2026-11-18 (388 wypowiedzi). Lista wypowiedzi z API: `t10_p69_2026-11-18_list.json`.

| Plik (num) | Co to jest | Na co uważać w parserze |
|---|---|---|
| 000 | Przebieg posiedzenia (cały dzień, 124 KB) | Inna struktura: prowadzący jako `<p class="marsz">`, pozostali mówcy tylko jako linki `<p class="mowca-link">`; brak punktu porządku na górze. Raczej nie indeksować jako wypowiedź. |
| 001 | Sekretarz Poseł, komunikaty | Funkcja „Sekretarz Poseł” |
| 002 | Poseł, pytanie w sprawach bieżących | Najprostszy przypadek. Wtrącenia `(Dzwonek)`, `(Oklaski)` w środku tekstu |
| 003 | Podsekretarz stanu (ministerstwo) | `memberID` = 0, długa funkcja w nagłówku |
| 025 | Wiceprezes Rady Ministrów, Minister Cyfryzacji | Funkcja z przecinkiem |
| 080 | Poseł Sprawozdawca | „Sprawozdawca” w nagłówku, w liście `rapporteur: true` |
| 103 | Poseł, tekst niewygłoszony | Dopisek „(tekst niewygłoszony)” w nagłówku, w liście `unspoken: true` i brak `startDateTime`/`endDateTime` |
| 235 | Najdłuższa wypowiedź dnia (sekretarz stanu, ok. 17 min) | **W środku wymiana z wicemarszałkiem** zapisana jako zwykłe akapity `<p>Wicemarszałek Szymon Hołownia:</p>`. Bez podziału na segmenty słowa marszałka zostałyby przypisane ministrowi |
| 353 | Poseł, oświadczenie (koniec dnia) | Punkt „Oświadczenia.” to sam `<p class="punkt-tytul">` bez `<h2 class="punkt">` z numerem → `agenda_item.number = null`. Wtrącenia innego posła w nawiasach |

Obserwacje (do raportu `docs/dane.md`):
- **HTML nie podaje klubu.** Nagłówek to tylko funkcja + imię i nazwisko (`<h2 class="mowca">Poseł Lidia Czechak:</h2>`).
  Klub trzeba brać z `memberID` (lista wypowiedzi) i historii członkostwa w klubach. Lista wypowiedzi też nie ma klubu.
- Punkt porządku: `<h2 class="punkt">` (numer) + `<p class="punkt-tytul">` (tytuł, często z numerami druków, np. „druki nr 3138 i 3329”).
- Data w `<h1>` w formacie `DD-MM-RRRR`; numer dnia posiedzenia też jest w `<h1>`.
- Pliki mają końce linii CRLF, a tekst jest łamany twardo w środku zdań; akapity zaczynają się od 4 spacji.
- Wtrącenia stenografów w nawiasach: `(Dzwonek)`, `(Oklaski)`, `(Wznowienie posiedzenia o godz. ...)`.
- Pole `secretary` w liście wypowiedzi jest `true` nie tylko dla sekretarza posiedzenia (001), ale też dla „Sekretarza Stanu” w ministerstwie (235). Nie da się na nim polegać przy rozróżnianiu tych ról; zapisujemy je tak, jak podaje API.
- Na końcu link „Przebieg posiedzenia” (`href="0#002"`) — kotwica do wypowiedzi w przebiegu dnia.

## Format oczekiwanego wyniku (`.json`)

Parser czyta tylko HTML i nazwę pliku (kadencja, posiedzenie, data, numer). Klub, `memberID`, godziny
i rozbicie etykiety na funkcję i nazwisko dochodzą później z listy wypowiedzi i tabeli posłów.

```jsonc
{
  "kind": "statement",            // albo "day_overview" dla num 0 (wtedy tylko pola do source_url)
  "term": 10, "sitting": 69, "sitting_day": 2, "date": "2026-11-18", "num": 2,
  "source_url": "https://api.sejm.gov.pl/sejm/term10/proceedings/69/2026-11-18/transcripts/2",
  "agenda_item": {                // null, jeśli brak punktu porządku
    "number": 14,
    "title": "Pytania w sprawach bieżących.",
    "prints": []                  // numery druków jako tekst (bywają z literą, np. "3138-A"), z „(druki nr 3138 i 3329)” w tytule
  },
  "speaker_label": "Poseł Lidia Czechak",   // z <h2 class="mowca">, bez dwukropka i bez „(tekst niewygłoszony)”
  "rapporteur": false,            // „Sprawozdawca” w etykiecie
  "unspoken": false,              // „(tekst niewygłoszony)” w etykiecie
  "segments": [                   // zwykle jeden; nowy segment przy akapicie „Marszałek/Wicemarszałek …:” lub powrocie głównego mówcy
    {
      "speaker_label": "Poseł Lidia Czechak",
      "paragraphs": ["…", "…"],
      "interjections": [          // wtrącenia w nawiasach, wycięte z akapitów
        {"speaker": null, "text": "Dzwonek", "paragraph": 1},
        {"speaker": "Poseł Lidia Czechak", "text": "No w 2027 r. nie może.", "paragraph": 1}
      ]
    }
  ]
}
```

Zasady normalizacji tekstu:
- CRLF i twarde łamanie linii → jedna spacja; wielokrotne spacje → jedna; bez wcięcia na początku akapitu.
- Indeksy: `<sup>`/`<sub>` (z atrybutami lub bez) z cyframi i znakami +/− → znaki Unicode („m²”, „m⁻³”, „Ca²⁺”, „CO₂”); inna treść zostaje widoczna jako `^{…}` / `_{…}` (spacje zwinięte do jednej, nawiasy i klamry w środku jako ⁽⁾ / ₍₎, żeby nie kończyły wtrącenia); sąsiednie indeksy sklejają się („x²³”). Pusty indeks (`<sup> </sup>`) znika. Zagnieżdżone indeksy nie są obsługiwane (brak w danych). Dotyczy też tytułu punktu, a numer druku zachowuje indeks („123¹”).
- Notatki stenografa rozpoznawane całymi słowami: „(Gwar na sali)” to wtrącenie, „(Gwarancje dla rodzin)” to treść.
- Encje HTML zamienione na znaki. Dziwne znaki ze źródła zostają bez zmian (np. `˝Barwy dojrzałości˝` w 001).
- Wtrącenia: `(Dzwonek)`, `(Oklaski)` itp. (speaker = null) oraz `(Poseł X: tekst)` (speaker = „Poseł X”) są wycinane z akapitu,
  a spacja przed znakiem interpunkcyjnym, która po nich zostaje, jest usuwana („ludzie (Dzwonek), osoby” → „ludzie, osoby”).
- Nawiasy będące treścią zostają, np. „(druki nr 3138 i 3329)”.
- `(Głos z sali: …)` to wtrącenie bez znanego mówcy: speaker = null, a text zawiera całość, łącznie z „Głos z sali:”.
- Etykieta mówcy w treści (nowy segment) to akapit zakończony dwukropkiem, który zaczyna się od funkcji
  (Marszałek, Wicemarszałek, Poseł, Posłanka, Minister, Sekretarz, Podsekretarz, Prezes, Wiceprezes…) i nie zawiera `.`, `!` ani `?`.
  Akapit „Informuję, że dziś odbędą się posiedzenia Komisji:” nie jest etykietą.
- `paragraph` w wtrąceniu: numer akapitu segmentu (od 0), w którym padło, albo po którym padło, jeśli było osobnym akapitem.
- Akapit z samą etykietą mówcy nie trafia do `paragraphs`.

Wyniki przygotował Claude jednorazowym skryptem (nie parserem projektu) i trzeba je przejrzeć. Testy: `tests/ingest/`.
