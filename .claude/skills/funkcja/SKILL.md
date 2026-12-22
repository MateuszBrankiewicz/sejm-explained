---
name: funkcja
description: Tryb pracy nad nową funkcją w projekcie Sejm po ludzku. Plan i stop na zgodę użytkownika, testy pisze subagent Claude, kod pisze Antigravity przez T3 Code, potem kontrola na prawdziwych danych, recenzja i PR. Używaj przy każdej nowej funkcji lub większej zmianie zachowania, nie przy drobnych poprawkach.
---

# Nowa funkcja: plan → zgoda → testy → kod → kontrola → recenzja → PR

Prowadzisz całość. Testy i kod piszą różne modele, a Ty sprawdzasz wynik sam, nie z raportów.

## 1. Plan
- Przeczytaj `docs/roadmap.md`, `docs/decyzje.md` i kod, którego funkcja dotyka.
- Obejrzyj prawdziwe dane, zanim zapiszesz kontrakt: braki, powtórzenia, dziwne wartości, liczności. Zapytania do API Sejmu tylko przez `SejmClient.from_settings`, pojedyncze, z katalogiem roboczym w scratchpadzie. Limit 60 zapytań na minutę jest wspólny z usługą `sejm-fetch`.
- Załóż gałąź `feat/<nazwa>` z aktualnego `origin/main`.
- Zapisz w scratchpadzie plik planu po angielsku: fakty o danych, kontrakt (sygnatury, pola, reguły, błędy, kody wyjścia), poza zakresem.
- Pokaż użytkownikowi krótki plan po polsku: co powstanie, co tracimy lub upraszczamy, jakie decyzje są do podjęcia.

**STOP. Zakończ turę i czekaj na wyraźne „ok” użytkownika.** Bez niego nie uruchamiaj testów, subagentów ani zleceń. Zmiana planu oznacza ponowne pokazanie go. Jedyny wyjątek: użytkownik w tym samym zleceniu napisał, żeby nie czekać.

## 2. Testy (subagent Claude)
- Narzędzie `Agent`, typ `builder`. W zleceniu: ścieżka planu, pliki wzorcowe, zmiany tylko w `tests/`, bez sieci, bez commitów, bez ruszania `data/raw` i usługi `sejm-fetch`.
- Każda reguła kontraktu ma test, który padnie po jej złamaniu. Subagent dowodzi na roboczej implementacji poza repo, że testy da się spełnić.
- Przeczytaj testy i zmiany w istniejących testach. Żadna asercja nie może być osłabiona. Potwierdź, że testy są czerwone z właściwego powodu.
- Zapisz sumy kontrolne wszystkich plików w `tests/` (sha256, w scratchpadzie).

## 3. Kod (Antigravity)
- `orchestrator_capabilities`, potem `delegate_task`: `providerInstanceId: "antigravity"`, model `gemini-4-neon`, chyba że użytkownik wskaże inny. Gdy Antigravity jest niedostępne, powiedz o tym i zapytaj. Nie zmieniaj wykonawcy po cichu.
- W zleceniu: ścieżka planu, testy, pliki wzorcowe, zamknięta lista plików do zmiany oraz zakazy: `tests/`, `.env`, `data/raw`, sieć, `make load`, nowe zależności, wyciszanie pyrighta, commity.
- Gotowe, gdy przechodzi `make check` i `uv run pytest -m "not slow"`.
- Nie odpytuj o stan. Zakończenie zlecenia samo budzi wątek.

## 4. Kontrola
- Porównaj sumy kontrolne testów i przeczytaj cały diff.
- Uruchom `make check`, `make test-all` i funkcję na prawdziwych danych. Ładowanie puść dwa razy: drugie nie może nic zmienić.
- Podczas pobierania w tle ostatni dzień bywa niepełny. Sprawdź, czy pominięte rekordy to tylko on.
- Większe błędy odeślij do Antigravity, najwyżej dwa razy, potem zapytaj użytkownika. Drobne popraw sam, najpierw test.

## 5. Recenzja
- Agent `reviewer`: plan, diff i prawdziwe dane, prośba o konkretne scenariusze błędów.
- Realne błędy popraw, zaczynając od testu. Uwagi zmieniające kontrakt opisz użytkownikowi jako decyzję.

## 6. Koniec
- `docs/roadmap.md`, wpis w `docs/decyzje.md`, a przy błędzie działającego systemu także `FAILURE_ANALYSIS.md`.
- Commity i PR do `main` (zgoda na plan je obejmuje). Merge robi użytkownik.
- Raport: co działa, liczby z prawdziwych danych, co pominięto i co zostało do decyzji.
