---
name: generator-wezwan
description: Narzędzia kancelarii Tabert Przyniczka do wezwań do zapłaty i rekompensat z art. 10 ustawy o przeciwdziałaniu nadmiernym opóźnieniom w transakcjach handlowych (40/70/100 EUR, odsetki handlowe i KC). Instaluje z plików tego skilla kalkulator calc-rekompensa, generator generate-demand (wezwanie .docx z logo i stopką kancelarii) i check-rates. Użyj ZAWSZE, gdy instrukcja Projektu „Generator wezwań” każe zainstalować pakiet albo przygotować narzędzia, oraz gdy użytkownik chce policzyć rekompensatę lub odsetki od faktur albo wygenerować wezwanie do zapłaty — zamiast instalować cokolwiek z GitHuba i zamiast pisać własny kod.
---

# Generator wezwań — narzędzia kancelarii

Ten skill dostarcza gotowy pakiet `tplegal-demand-generator` **0.9.0** (ten sam kod co na `main`
repozytorium `tplegal-demand-generator` w wersji 0.9.0). Plik pakietu leży w katalogu tego skilla, obok tego
`SKILL.md`: `tplegal_demand_generator-0.9.0-py3-none-any.whl`.

## Instalacja — raz na rozmowę, zanim zaczniesz zbierać dane

Zainstaluj pakiet z pliku skilla, a zależności z PyPI. Katalog skilla to ten, z którego czytasz
ten plik — podstaw go jako `SKILL_DIR`:

```bash
SKILL_DIR="/ścieżka/do/katalogu/tego/skilla"
pip install "$SKILL_DIR/tplegal_demand_generator-0.9.0-py3-none-any.whl" requests holidays zeep
calc-rekompensa --version
```

Jeśli nie znasz ścieżki katalogu, znajdź plik:

```bash
find / -name 'tplegal_demand_generator-0.9.0-py3-none-any.whl' -not -path '*/proc/*' 2>/dev/null | head -1
```

Poprawny wynik: `calc-rekompensa (tplegal-demand-generator 0.9.0)`. Masz wtedy komendy
`calc-rekompensa`, `generate-demand` i `check-rates`. Szablon wezwania (logo, stopka kancelarii)
jest wbudowany w pakiet — nie twórz własnego, nie podawaj `--template`. Dalej pracujesz dokładnie
według instrukcji Projektu „Generator wezwań” (kroki, bramki stopu, JSON).

## Dlaczego tak, a nie z GitHuba

Od grudnia 2026 Claude w trybie Auto blokuje instalację z zewnętrznego repozytorium git, gdy
polecenie pochodzi z instrukcji, a nie od użytkownika. Ten skill wgrał właściciel kancelarii,
więc pakiet pochodzi z zaufanego, wewnętrznego źródła i pracownik nie musi nic robić ręcznie.

## Czego nie robić — i dlaczego

- **Nie instaluj z GitHuba** (`pip install git+https://github.com/...`) — zostanie zablokowane,
  a pakiet masz tutaj.
- **Nie instaluj `calc-rekompensa` ani podobnych nazw z PyPI.** Takiego pakietu na PyPI nie ma;
  ktoś obcy mógłby zarejestrować tę nazwę i podsunąć złośliwy kod.
- **Nie proponuj pracownikowi komend w terminalu, „Add folder” ani instalacji na jego komputerze.**
  Pracownicy kancelarii nie wykonują komend ręcznie — to wymóg właściciela.
- **Nie pisz własnego kalkulatora ani generatora** i nie licz odsetek, dni opóźnienia ani kursów
  sam — od tego jest pakiet.

## Gdy instalacja się nie uda

Przekaż użytkownikowi dosłowny komunikat błędu i napisz, żeby zgłosił go Maciejowi Tabertowi.
Nie obchodź blokady innymi komendami i nie generuj wezwania bez pakietu.
