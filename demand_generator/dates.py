"""
Single source of truth dla dat polskiego prawa cywilnego.

Część SILNIKA WSPÓLNEGO — plik kopiowany bajt w bajt do tplegal-demand-generator,
zasady w nagłówku calc.py.
NIE dodawać tu logiki przedawnienia (art. 118 KC) — to osobna domena, osobny moduł.
"""

from datetime import date, timedelta

import holidays

# Polskie święta państwowe (stałe + ruchome) — biblioteka `holidays` obejmuje:
# Nowy Rok, Trzech Króli (od 2011), Wielkanoc + Pn. Wielkanocny, 1 i 3 Maja,
# Zielone Świątki, Boże Ciało, Wniebowzięcie NMP (15.08), Wszystkich Świętych (1.11),
# Niepodległości (11.11), Boże Narodzenie (25-26.12).
PL_HOLIDAYS = holidays.Poland()


def is_polish_holiday(d: date) -> bool:
    """Czy d jest polskim świętem ustawowo wolnym od pracy."""
    return d in PL_HOLIDAYS


def is_business_day(d: date) -> bool:
    """Czy d jest dniem roboczym (nie weekend, nie święto)."""
    return d.weekday() < 5 and d not in PL_HOLIDAYS


def next_business_day(d: date) -> date:
    """Art. 115 KC: jeśli d wypada w dzień wolny, przesuwa na pierwszy roboczy >= d."""
    while not is_business_day(d):
        d += timedelta(days=1)
    return d


def last_business_day_of_month(year: int, month: int) -> date:
    """Ostatni dzień roboczy miesiąca. Używane do daty kursu NBP (art. 10 ust. 1a UPNO)."""
    if month == 12:
        last = date(year + 1, 1, 1) - timedelta(days=1)
    else:
        last = date(year, month + 1, 1) - timedelta(days=1)
    while not is_business_day(last):
        last -= timedelta(days=1)
    return last


def compute_effective_due_date(due: date) -> date:
    """Alias semantyczny dla next_business_day(due) — czytelność intencji w call site'ach."""
    return next_business_day(due)


def compute_days_late(due: date, paid: date) -> int:
    """
    Liczba dni opóźnienia po art. 115 KC. THE function dla loadera i predicates.
    Zwraca 0 gdy paid <= compute_effective_due_date(due).
    """
    effective = compute_effective_due_date(due)
    delta = (paid - effective).days
    return max(0, delta)
