#!/usr/bin/env python3
"""
rekompensa.pl — Generator wezwań do zapłaty (standalone)
Wypełnia template wezwanie_template.docx danymi z JSON.

Użycie:
    generate-demand --json input.json --template wezwanie.docx --output output.docx
"""

import json
import os
import re
import sys
import argparse
import zipfile
import tempfile
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

# ---------------------------------------------------------------------------
# Normalizacja nazw podmiotów — import z demand_utils (flat)
# ---------------------------------------------------------------------------

from demand_generator.calc import OCENIONE_DEBTOR_TYPES, DebtorType  # noqa: E402
from demand_generator.utils import (  # noqa: E402
    DEBTOR_TYPE_KEY,
    find_misspelled_debtor_type_keys,
    format_bank_account,
    normalize_entity_name,
)

# Brak statusu dłużnika = pismo powołujące art. 7 ust. 1. Wolno tak przyjąć (cały
# dotychczasowy portfel jest prywatny), ale nie po cichu — bliźniak komunikatu
# z calc_cli, bo pismo i kwota muszą mówić to samo także o tym, czego nie wiedzą.
NO_DEBTOR_TYPE_WARNING = (
    'UWAGA: brak "debtor_type" — pismo powoła art. 7 ust. 1 (dłużnik prywatny). '
    "Dla podmiotu publicznego, w tym leczniczego, wezwania z tego narzędzia nie "
    "generujemy: podstawą jest art. 8 ust. 1, a reżim art. 8 jest niekompletny."
)

# ---------------------------------------------------------------------------
# Warianty tonalne — single source of truth in demand_variants.py
# ---------------------------------------------------------------------------

from demand_generator.variants import (  # noqa: E402
    DEMAND_VARIANTS,
    TEMPLATE_THREAT_ORIGINAL as TEMPLATE_THREAT,
    TEMPLATE_CLOSING_ORIGINAL as TEMPLATE_CLOSING,
)

# ---------------------------------------------------------------------------
# Wymagane klucze w data dict dla fill_template_from_dict
# ---------------------------------------------------------------------------

REQUIRED_FIELDS = [
    "creditor_name",
    "debtor_name",
]

# ---------------------------------------------------------------------------
# Kwota słownie (polski)
# ---------------------------------------------------------------------------

_ONES = [
    "", "jeden", "dwa", "trzy", "cztery", "pięć",
    "sześć", "siedem", "osiem", "dziewięć",
]
_TEENS = [
    "dziesięć", "jedenaście", "dwanaście", "trzynaście", "czternaście",
    "piętnaście", "szesnaście", "siedemnaście", "osiemnaście", "dziewiętnaście",
]
_TENS = [
    "", "dziesięć", "dwadzieścia", "trzydzieści", "czterdzieści",
    "pięćdziesiąt", "sześćdziesiąt", "siedemdziesiąt", "osiemdziesiąt", "dziewięćdziesiąt",
]
_HUNDREDS = [
    "", "sto", "dwieście", "trzysta", "czterysta",
    "pięćset", "sześćset", "siedemset", "osiemset", "dziewięćset",
]

# (singular, plural_2_4, plural_5+)
_GROUPS = [
    ("", "", ""),
    ("tysiąc", "tysiące", "tysięcy"),
    ("milion", "miliony", "milionów"),
]


def _plural_form(n, singular, plural_2_4, plural_5_plus):
    """Wybiera formę polskiego rzeczownika dla liczebnika."""
    if n == 1:
        return singular
    last_two = n % 100
    last_one = n % 10
    if 12 <= last_two <= 14:
        return plural_5_plus
    if 2 <= last_one <= 4:
        return plural_2_4
    return plural_5_plus


def _chunk_to_words(n):
    """Konwertuje liczbę 0-999 na słowa."""
    if n == 0:
        return ""
    parts = []
    h = n // 100
    remainder = n % 100
    if h > 0:
        parts.append(_HUNDREDS[h])
    if 10 <= remainder <= 19:
        parts.append(_TEENS[remainder - 10])
    else:
        t = remainder // 10
        o = remainder % 10
        if t > 0:
            parts.append(_TENS[t])
        if o > 0:
            parts.append(_ONES[o])
    return " ".join(parts)


def kwota_slownie(amount):
    """
    Konwertuje kwotę Decimal/float na tekst polski.
    Np. 157720.00 -> "sto pięćdziesiąt siedem tysięcy siedemset dwadzieścia złotych 00/100"
    """
    amount = Decimal(str(amount)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    integer_part = int(amount)
    fractional = int((amount - integer_part) * 100)

    if integer_part == 0:
        words = "zero"
    else:
        chunks = []
        n = integer_part
        while n > 0:
            chunks.append(n % 1000)
            n //= 1000

        word_parts = []
        for i in reversed(range(len(chunks))):
            chunk = chunks[i]
            if chunk == 0:
                continue
            chunk_words = _chunk_to_words(chunk)
            if i == 0:
                word_parts.append(chunk_words)
            else:
                group_name = _plural_form(
                    chunk,
                    _GROUPS[i][0],
                    _GROUPS[i][1],
                    _GROUPS[i][2],
                )
                # Specjalny przypadek: "tysiąc" (nie "jeden tysiąc")
                if chunk == 1 and i >= 1:
                    word_parts.append(group_name)
                else:
                    word_parts.append(f"{chunk_words} {group_name}")

        words = " ".join(word_parts).strip()

    # Forma "złotych"
    last_two = integer_part % 100
    last_one = integer_part % 10
    if integer_part == 1:
        zloty = "złoty"
    elif 12 <= last_two <= 14:
        zloty = "złotych"
    elif 2 <= last_one <= 4:
        zloty = "złote"
    else:
        zloty = "złotych"

    return f"{words} {zloty} {fractional:02d}/100"


# ---------------------------------------------------------------------------
# Art. 10 — referencja ustawowa zależna od tierów
# ---------------------------------------------------------------------------

def podstawa_odsetek(debtor_type=None) -> str:
    """Podstawa prawna odsetek za opóźnienie — zależna od statusu dłużnika.

    Art. 7 ust. 1 ustawy z 8.03.2013 WPROST wyłącza transakcje, w których
    dłużnikiem jest podmiot publiczny — dla nich podstawą jest art. 8 ust. 1.
    Rekompensata z art. 10 bez zmian (art. 10 ust. 1 odsyła do obu przepisów).

    „powołanej ustawy" jest poprawne, bo pełny tytuł z Dz.U. cytuje wcześniejszy
    punkt wyliczenia (o rekompensacie).

    None / brak wartości → dłużnik prywatny (tak wygląda cały dotychczasowy
    portfel; klasyfikacja podmiotu publicznego to świadoma decyzja radcy).

    Od wersji 0.5.0 gałąź z art. 8 ust. 1 jest z generatora NIEOSIĄGALNA:
    _require_private_debtor odmawia wcześniej wygenerowania pisma, bo kwoty dla
    podmiotu publicznego są zablokowane w kalkulatorze. Brzmienie zostaje na
    czas, gdy reżim art. 8 zostanie domknięty — usunięcie go wróciłoby wtedy
    jako regresja.
    """
    # Puste/białe znaki liczą się jak brak wartości — tak samo, jak czyta je
    # bramka _require_private_debtor. Bez tego pismo dla `"debtor_type": ""`
    # padało na ValueError z wnętrza enuma, choć bramka tę samą wartość właśnie
    # uznała za brak statusu.
    if isinstance(debtor_type, str):
        debtor_type = debtor_type.strip()
    if not debtor_type:
        return "art. 7 ust. 1 powołanej ustawy"

    publiczne = {DebtorType.PUBLIC_NON_MEDICAL, DebtorType.PUBLIC_MEDICAL}
    debtor_type = DebtorType(debtor_type)
    if debtor_type not in OCENIONE_DEBTOR_TYPES:
        raise ValueError(f"debtor_type={debtor_type.value}: dłużnik nieoceniony, brak podstawy odsetek")
    if debtor_type in publiczne:
        return "art. 8 ust. 1 powołanej ustawy"
    return "art. 7 ust. 1 powołanej ustawy"


def art_10_reference(tiers: set) -> str:
    """
    Generuje referencję do art. 10 ustawy w zależności od tierów rekompensat.

    EUR_40  = art. 10 ust. 1 pkt 1
    EUR_70  = art. 10 ust. 1 pkt 2
    EUR_100 = art. 10 ust. 1 pkt 3

    Jeśli mix tierów -> "art. 10 ust. 1 pkt 1, 2 i 3" (odpowiednio).
    """
    tier_map = {
        "EUR_40": "1",
        "EUR_70": "2",
        "EUR_100": "3",
    }
    pkts = sorted(tier_map[t] for t in tiers if t in tier_map)

    if not pkts:
        return "10 ust. 1"

    if len(pkts) == 1:
        pkt_str = f"pkt {pkts[0]}"
    elif len(pkts) == 2:
        pkt_str = f"pkt {pkts[0]} i {pkts[1]}"
    else:
        pkt_str = f"pkt {pkts[0]}, {pkts[1]} i {pkts[2]}"

    return f"10 ust. 1 {pkt_str}"


# ---------------------------------------------------------------------------
# Format kwoty z niełamliwą spacją (jak w oryginale)
# ---------------------------------------------------------------------------

def format_pln(amount) -> str:
    """Formatuje kwotę PLN: 157\u00a0720,00"""
    amount = Decimal(str(amount)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    integer_part = int(amount)
    fractional = int((amount - integer_part) * 100)

    # Grupowanie tysięcy z niełamliwą spacją
    int_str = f"{integer_part:,}".replace(",", "\u00a0")
    return f"{int_str},{fractional:02d}"


# ---------------------------------------------------------------------------
# Format helpers for invoice table
# ---------------------------------------------------------------------------

def format_pln_zl(amount) -> str:
    """Formatuje kwotę: 1 234,56 zł (z niełamliwą spacją jako separator tysięcy)."""
    amount = Decimal(str(amount))
    integer_part = int(amount)
    fractional = int(abs(amount - integer_part) * 100)
    int_str = f"{integer_part:,}".replace(",", "\u00a0")
    return f"{int_str},{fractional:02d} zł"


def format_date_pl(d) -> str:
    """DD.MM.YYYY from date or ISO string."""
    if isinstance(d, str):
        d = date.fromisoformat(d)
    return f"{d.day:02d}.{d.month:02d}.{d.year}"


# ---------------------------------------------------------------------------
# DOCX table generation — WordprocessingML XML
# ---------------------------------------------------------------------------

# Suma szerokości 9 040 twipów ≤ 9 066 (A4 minus marginesy 1 417 z wzoru pisma).
# „Do zapłaty" od 0.8.2: przy wpłacie częściowej „Kwota brutto" to pełna kwota
# faktury, więc bez tej kolumny suma tabeli nie zgadzała się ze świadczeniem
# głównym z pkt 1 pisma (zgłoszenie z 25.09.2026).
# „Data zapłaty" od 0.8.3 zajmuje DWIE kolumny siatki (data | kwota wpłaty): każda
# wpłata ma własny wiersz, a komórki faktury są scalone w pionie. W 0.8.2 wszystkie
# wpłaty szły do jednej komórki — 13 wpłat = 27 linii w wąskiej kolumnie.
# Szerokości zmierzone na TNR 8 pt przy marginesie komórki 57 (CELL_MARGIN):
# najdłuższy nagłówek „Rekompensata" 1 013 + 114, data 720 + 114, kwota
# „489 888,00 zł" 875 + 114.
TABLE_COLUMNS = [
    ("Lp.", 380, "center"),
    ("Nr faktury", 1000, "left"),
    ("Kwota brutto", 1000, "right"),
    ("Do zapłaty", 1000, "right"),
    ("Termin zapłaty", 850, "center"),
    ("Data zapłaty", 1850, "center"),
    ("Dni opóźnienia", 870, "center"),
    ("Odsetki", 950, "right"),
    ("Rekompensata", 1140, "right"),
]
PAYMENT_COLUMN = 5
PAYMENT_SUBCOLUMNS = (850, 1000)  # data wpłaty | kwota wpłaty

FONT_SIZE_HPS = "16"  # 8pt in half-points
HEADER_BG = "D9D9D9"
CELL_MARGIN = 57  # twipy z każdej strony (TableGrid domyślnie 108)


def _cell_rpr(bold=False, size=FONT_SIZE_HPS):
    """Run properties for table cells."""
    parts = [
        '<w:rPr>',
        '<w:rFonts w:ascii="Times New Roman" w:hAnsi="Times New Roman" w:cs="Times New Roman"/>',
    ]
    if bold:
        parts.append('<w:b/><w:bCs/>')
    parts.append(f'<w:sz w:val="{size}"/><w:szCs w:val="{size}"/>')
    parts.append('</w:rPr>')
    return ''.join(parts)


def _cell_ppr(align="left"):
    """Paragraph properties for table cells."""
    jc_map = {"left": "left", "right": "right", "center": "center"}
    return (
        f'<w:pPr>'
        f'<w:spacing w:after="0" w:line="240" w:lineRule="auto"/>'
        f'<w:jc w:val="{jc_map.get(align, "left")}"/>'
        f'{_cell_rpr()}'
        f'</w:pPr>'
    )


def _tc(text: str, width: int, align="left", bold=False, shading=None,
        span=1, vmerge=None):
    """Generate a single table cell XML.

    `span` = ile kolumn siatki zajmuje komórka (w:gridSpan), `vmerge` = scalenie
    w pionie: "restart" w pierwszym wierszu faktury, "continue" w kolejnych
    (komórka kontynuacji jest pusta — Word pokazuje treść z pierwszej).
    """
    tc_pr = f'<w:tcPr><w:tcW w:w="{width}" w:type="dxa"/>'
    if span > 1:
        tc_pr += f'<w:gridSpan w:val="{span}"/>'
    if vmerge == "restart":
        tc_pr += '<w:vMerge w:val="restart"/>'
    elif vmerge == "continue":
        tc_pr += '<w:vMerge/>'
        text = ""
    if shading:
        tc_pr += f'<w:shd w:val="clear" w:color="auto" w:fill="{shading}"/>'
    tc_pr += '<w:vAlign w:val="center"/></w:tcPr>'

    rpr = _cell_rpr(bold=bold)
    # "\n" w tekście = złamanie wiersza w komórce
    runs = '<w:br/>'.join(
        f'<w:t xml:space="preserve">{_xml_escape(line)}</w:t>'
        for line in text.split("\n")
    )

    return (
        f'<w:tc>{tc_pr}'
        f'<w:p>{_cell_ppr(align)}'
        f'<w:r>{rpr}{runs}</w:r>'
        f'</w:p></w:tc>'
    )


def _border_attr(tag):
    return f'<w:{tag} w:val="single" w:sz="4" w:space="0" w:color="auto"/>'


def _outstanding(inv: dict) -> Decimal:
    """Reszta do zapłaty z wiersza tabeli.

    `outstanding_pln` z kalkulatora, gdy jest. Wiersz sprzed 0.8.2 go nie ma —
    wtedy obowiązuje stary kontrakt: jest `payment_date` = zapłacona w całości
    (0), brak = cała kwota brutto do zapłaty.
    """
    if inv.get("outstanding_pln") is not None:
        return Decimal(str(inv["outstanding_pln"]))
    if inv.get("payment_date"):
        return Decimal("0")
    return Decimal(str(inv.get("gross_amount", 0)))


def _payment_rows(inv: dict) -> list[tuple[str, ...]]:
    """Treść kolumny „Data zapłaty" — jedna krotka na wiersz tabeli.

    Krotka 1-elementowa = komórka na obie podkolumny, 2-elementowa = (data, kwota).
    Wpłaty częściowe (`payments`) wypisane są z datą i kwotą, każda w osobnym
    wierszu — inaczej faktura wyglądała na niezapłaconą (samo „—"), a odsetki od
    spłaconej części nie miały w tabeli żadnego oparcia. Jedna wpłata całości =
    sama data, jak dotąd.
    """
    payments = inv.get("payments") or []
    partial = _outstanding(inv) > 0
    if payments and (partial or len(payments) > 1):
        rows: list[tuple[str, ...]] = [("częściowo",)] if partial else []
        for p in sorted(payments, key=lambda p: str(p["date"])):
            rows.append((format_date_pl(p["date"]), format_pln_zl(p["amount"])))
        return rows
    payment_date = inv.get("payment_date")
    if payment_date:
        return [(format_date_pl(payment_date),)]
    if payments:
        return [(format_date_pl(payments[-1]["date"]),)]
    return [("—",)]  # em dash for unpaid


def _invoice_rows_xml(idx: int, inv: dict) -> list[str]:
    """Wiersze tabeli jednej faktury: pierwszy niesie dane faktury, kolejne
    tylko wpłaty (reszta komórek scalona w pionie z pierwszym)."""
    invoice_cells = [
        str(idx),
        inv.get("invoice_number", ""),
        format_pln_zl(inv.get("gross_amount", 0)),
        format_pln_zl(_outstanding(inv)),
        format_date_pl(inv["due_date"]),
        None,  # „Data zapłaty" — z _payment_rows
        str(inv.get("delay_days", 0)),
        format_pln_zl(inv.get("interest_pln", 0)),
        format_pln_zl(inv.get("compensation_pln", 0)),
    ]
    payment_rows = _payment_rows(inv)
    merged = len(payment_rows) > 1
    rows = []
    for i, payment in enumerate(payment_rows):
        vmerge = None if not merged else ("restart" if i == 0 else "continue")
        cells = []
        for col, text in enumerate(invoice_cells):
            if col != PAYMENT_COLUMN:
                cells.append(_tc(text, TABLE_COLUMNS[col][1], "center", vmerge=vmerge))
            elif len(payment) == 1:
                cells.append(_tc(payment[0], TABLE_COLUMNS[col][1], "center", span=2))
            else:
                cells.append(_tc(payment[0], PAYMENT_SUBCOLUMNS[0], "center"))
                cells.append(_tc(payment[1], PAYMENT_SUBCOLUMNS[1], "right"))
        rows.append(f'<w:tr><w:trPr><w:cantSplit/></w:trPr>{"".join(cells)}</w:tr>')
    return rows


def _require_table_matches_principal(data: dict, invoices_detail: list[dict]) -> None:
    """Suma kolumny „Do zapłaty" = świadczenie główne z pisma.

    Sprawdzane tylko, gdy KAŻDY wiersz niesie `outstanding_pln` (kontrakt 0.8.2) —
    wiersz bez pola liczy się starym kontraktem, a stare JSON-y mają działać
    bez zmian. Rozjazd znaczy, że pola przepisano z wyniku kalkulatora z błędem,
    a pismo byłoby wewnętrznie sprzeczne.
    """
    if not all(inv.get("outstanding_pln") is not None for inv in invoices_detail):
        return
    total = sum((_outstanding(inv) for inv in invoices_detail), Decimal("0"))
    principal = _money_value(data, "total_principal_pln")
    if total.quantize(Decimal("0.01")) != principal.quantize(Decimal("0.01")):
        raise ValueError(
            f"Suma kolumny „Do zapłaty” ({total}) ≠ total_principal_pln "
            f"({principal}) — invoices_detail nie zgadza się z wynikiem "
            "kalkulatora (outstanding_pln / total_outstanding_pln)"
        )


def _require_table_matches_interest(data: dict, invoices_detail: list[dict]) -> None:
    """Odsetki zapłacone (noty odsetkowe): wiersze tabeli = kwoty z pisma.

    1. Suma `interest_paid_pln` z wierszy = `total_interest_paid_pln` (brak = 0) —
       inaczej zdanie o zapłaconych odsetkach mówiłoby co innego niż kalkulator.
    2. Suma kolumny „Odsetki" = `total_interest_pln` — sprawdzane, gdy KAŻDY
       wiersz niesie `interest_pln`. Kolumna pokazuje odsetki DO ZAPŁATY
       (`interest_outstanding`); przepisane `interest` (naliczone) dałoby tabelę
       sprzeczną z kwotą odsetek w piśmie — także wtedy, gdy oba pola
       zapłaconych odsetek pominięto. Bez not `interest` = `interest_outstanding`,
       a wynik kalkulatora sumuje się co do grosza, więc poprawne JSON-y
       przechodzą jak dotąd.
    """
    paid_rows = sum(
        (
            _paid_amount(inv.get("interest_paid_pln"),
                         f"interest_paid_pln ({inv.get('invoice_number', '?')})")
            for inv in invoices_detail
        ),
        Decimal("0"),
    )
    paid_total = _interest_paid_value(data)
    if paid_rows != paid_total:
        raise ValueError(
            f"Suma interest_paid_pln w invoices_detail ({paid_rows}) ≠ "
            f"total_interest_paid_pln ({paid_total}) — przepisz oba pola z wyniku "
            "kalkulatora (interest_paid / total_interest_paid_pln)"
        )
    if not all(inv.get("interest_pln") is not None for inv in invoices_detail):
        return
    column = sum(
        (Decimal(str(inv["interest_pln"])) for inv in invoices_detail),
        Decimal("0"),
    )
    interest = _money_value(data, "total_interest_pln")
    if column.quantize(Decimal("0.01")) != interest.quantize(Decimal("0.01")):
        raise ValueError(
            f"Suma kolumny „Odsetki” ({column}) ≠ total_interest_pln ({interest}) — "
            "interest_pln w wierszu to interest_outstanding z wyniku kalkulatora "
            "(do zapłaty, po odliczeniu not), nie interest (naliczone)"
        )


def build_invoice_table_xml(invoices_detail: list[dict]) -> str:
    """
    Build DOCX XML <w:tbl> for invoice table from invoices_detail list.

    Each item in invoices_detail:
        invoice_number, gross_amount, due_date, payment_date (or null),
        delay_days, interest_pln, compensation_pln
        (od 0.8.2, opcjonalnie) outstanding_pln — reszta do zapłaty,
        payments — [{"date", "amount"}] wpłaty częściowe
        (od 0.9.0, opcjonalnie) interest_paid_pln — odsetki zapłacone (noty);
        kolumna „Odsetki" pokazuje wtedy interest_pln = odsetki DO ZAPŁATY
    Od 0.8.3 każda wpłata ma osobny wiersz, komórki faktury są scalone w pionie.
    """
    borders = ''.join(_border_attr(t) for t in
                      ['top', 'left', 'bottom', 'right', 'insideH', 'insideV'])
    grid_widths = []
    for i, col in enumerate(TABLE_COLUMNS):
        grid_widths.extend(PAYMENT_SUBCOLUMNS if i == PAYMENT_COLUMN else [col[1]])
    grid = ''.join(f'<w:gridCol w:w="{w}"/>' for w in grid_widths)

    tbl_pr = (
        '<w:tblPr>'
        '<w:tblStyle w:val="TableGrid"/>'
        '<w:tblW w:w="0" w:type="auto"/>'
        '<w:jc w:val="center"/>'
        f'<w:tblBorders>{borders}</w:tblBorders>'
        f'<w:tblCellMar><w:left w:w="{CELL_MARGIN}" w:type="dxa"/>'
        f'<w:right w:w="{CELL_MARGIN}" w:type="dxa"/></w:tblCellMar>'
        '<w:tblLook w:val="04A0" w:firstRow="1" w:lastRow="0" '
        'w:firstColumn="0" w:lastColumn="0" w:noHBand="0" w:noVBand="1"/>'
        '</w:tblPr>'
    )

    header_cells = ''.join(
        _tc(col[0], col[1], align="center", bold=True, shading=HEADER_BG,
            span=2 if i == PAYMENT_COLUMN else 1)
        for i, col in enumerate(TABLE_COLUMNS)
    )
    header_row = f'<w:tr><w:trPr><w:tblHeader/></w:trPr>{header_cells}</w:tr>'

    data_rows = []
    for idx, inv in enumerate(invoices_detail, 1):
        data_rows.extend(_invoice_rows_xml(idx, inv))

    table = f'<w:tbl>{tbl_pr}<w:tblGrid>{grid}</w:tblGrid>{header_row}{"".join(data_rows)}</w:tbl>'
    return f'<w:p><w:pPr><w:spacing w:after="0"/></w:pPr></w:p>{table}<w:p><w:pPr><w:spacing w:after="0"/></w:pPr></w:p>'


def _require_private_debtor(data: dict) -> None:
    """Odmowa wygenerowania wezwania dla dłużnika publicznego.

    Bez tej bramki generator wystawiał pismo WEWNĘTRZNIE SPRZECZNE: placeholder
    {{PODSTAWA_ODSETEK}} czytał debtor_type i pisał „art. 8 ust. 1", a kwoty
    przychodziły z kalkulatora, który dla podmiotu publicznego nie ma jak ich
    policzyć (art. 8 ust. 2/4a — limit terminu od DORĘCZENIA faktury, patrz
    _require_implemented_debtor_type w calc.py). Do wersji 0.4.0 nikt tego nie
    zauważał, bo CLI kalkulatora statusu w ogóle nie przyjmowało.

    Brak wartości = dłużnik prywatny — tak wygląda cały dotychczasowy portfel.
    O tej domyślnej wartości ostrzega calc_cli przy liczeniu kwot; tutaj byłoby
    to ostrzeżenie o statusie, którego to pismo i tak nie zmienia.

    podstawa_odsetek() zostaje z brzmieniem art. 8 — bramka jest zdjęciem
    ZAKRESU na czas, w którym reżim art. 8 jest niekompletny, nie usunięciem
    obsługi podmiotów publicznych. Kolumna rate_medical w calc.py stoi tam
    z tego samego powodu.
    """
    # Status podany pod nazwą, której nie czytamy (`debtorType`, `debtor-type`,
    # klucz ze spacją), zniknąłby bez śladu — a to kwalifikacja prawna, nie
    # literówka w adresie. Dlatego błąd, nie ciche pominięcie.
    misspelled = find_misspelled_debtor_type_keys(data)
    if misspelled:
        raise ValueError(
            "status dłużnika podany pod nieczytanym kluczem: "
            f"{', '.join(repr(k) for k in misspelled)}. Generator czyta wyłącznie "
            f'"{DEBTOR_TYPE_KEY}" — popraw nazwę klucza, żeby kwalifikacja nie '
            "została po cichu pominięta."
        )

    raw = data.get(DEBTOR_TYPE_KEY)
    if isinstance(raw, str):
        raw = raw.strip()
    if not raw:
        # Ta sama zasada co w kalkulatorze: wartość domyślną wolno przyjąć, ale
        # nie po cichu. Pismo powoła art. 7 ust. 1, więc czytelnik ma o tym
        # wiedzieć, zamiast wnioskować z braku komunikatu.
        print(NO_DEBTOR_TYPE_WARNING, file=sys.stderr)
        return

    try:
        debtor_type = DebtorType(raw)
        if debtor_type not in OCENIONE_DEBTOR_TYPES:
            raise ValueError(raw)
    except ValueError:
        raise ValueError(
            f"nieznana wartość debtor_type={raw!r}. Dozwolone: "
            f"{', '.join(t.value for t in OCENIONE_DEBTOR_TYPES)}."
        )

    if debtor_type != DebtorType.PRIVATE:
        raise ValueError(
            f"Dłużnik publiczny (debtor_type={debtor_type.value}) — wezwania nie "
            "generujemy. Podstawą odsetek jest art. 8 ust. 1, a nie art. 7 ust. 1, "
            "a reżim art. 8 jest niekompletny: art. 8 ust. 2/4a liczy termin "
            "zapłaty od DORĘCZENIA faktury, czego eksporty ERP nie zawierają. "
            "NIE zmieniaj statusu na 'private', żeby obejść blokadę — dostaniesz "
            "pismo z błędną podstawą prawną i zawyżonymi odsetkami. Zgłoś sprawę "
            "radcy."
        )


def _validate_template_input(template_path: Path, data: dict) -> None:
    if not template_path.exists():
        raise FileNotFoundError(f"Template not found: {template_path}")

    # Przed brakami pól, bo dla dłużnika publicznego pismo nie powstanie nawet
    # z kompletnymi danymi — uzupełnianie pól byłoby pracą na darmo.
    _require_private_debtor(data)

    missing = [f for f in REQUIRED_FIELDS if f not in data or data[f] is None]
    if missing:
        raise ValueError(f"Missing required fields: {', '.join(missing)}")


def _get_strategy_variant(strategy: str) -> dict:
    variant = DEMAND_VARIANTS.get(strategy)
    if not variant:
        raise ValueError(f"Unknown strategy: {strategy}. Available: {', '.join(DEMAND_VARIANTS.keys())}")
    return variant


def _money_value(data: dict, key: str) -> Decimal:
    value = data.get(key, 0)
    if value is None:
        # Silnik zwraca None, gdy czegoś NIE liczył (np. odsetki KC bez cutoff_date).
        raise ValueError(f"{key}: brak kwoty (null) — policz ją albo usuń pole")
    return Decimal(str(value))


def _paid_amount(value, label: str) -> Decimal:
    """Kwota odsetek zapłaconych z JSON-a: brak/null = 0, reszta musi być kwotą.

    Pusty napis, `false`, NaN czy ułamek grosza to błąd, nie zero — po cichu
    przyjęte 0 zgubiłoby zdanie o zapłaconych odsetkach, a NaN kończył się
    tracebackiem zamiast komunikatu.
    """
    if value is None:
        return Decimal("0")
    try:
        if isinstance(value, bool):
            raise TypeError
        paid = Decimal(str(value))
        if not paid.is_finite():
            raise ValueError
    except (ValueError, TypeError, ArithmeticError):
        raise ValueError(f"{label}: nieczytelna kwota {value!r}") from None
    if paid < 0:
        raise ValueError(f"{label} nie może być ujemne, jest {paid}")
    if paid != paid.quantize(Decimal("0.01")):
        raise ValueError(f"{label}: kwota {paid} nie jest w pełnych groszach")
    return paid


def _interest_paid_value(data: dict) -> Decimal:
    """`total_interest_paid_pln` — odsetki zapłacone przed wezwaniem; brak = 0."""
    return _paid_amount(data.get("total_interest_paid_pln"), "total_interest_paid_pln")


def odsetki_zaplacone_zdanie(interest_paid_pln) -> str:
    """Dopisek w punkcie o odsetkach handlowych — tylko gdy coś zapłacono.

    Bez niego odliczenie not odsetkowych byłoby w piśmie niewidoczne, a w tabeli
    przy fakturach z notą stałoby 0,00 zł bez słowa wyjaśnienia (zgłoszenie
    z 11.12.2026).
    """
    paid = Decimal(str(interest_paid_pln))
    if paid <= 0:
        return ""
    return f", po uwzględnieniu zapłaconych odsetek w kwocie {format_pln(paid)} zł"


def _build_placeholders(data: dict, variant: dict, use_table: bool) -> dict[str, str]:
    principal_pln = _money_value(data, "total_principal_pln")
    total_pln = _money_value(data, "total_compensation_pln")
    interest_pln = _money_value(data, "total_interest_pln")
    interest_paid_pln = _interest_paid_value(data)
    civil_interest_pln = _money_value(data, "total_civil_interest_pln")
    combined_pln = principal_pln + total_pln + interest_pln + civil_interest_pln

    if principal_pln == 0 and total_pln == 0 and interest_pln == 0 and civil_interest_pln == 0:
        raise ValueError(
            "Brak kwot do wezwania (total_principal_pln, total_compensation_pln, "
            "total_interest_pln, total_civil_interest_pln wszystkie = 0)"
        )

    placeholders = {
        "{{DATA}}": f"Leszno, dnia {_format_date(date.today())}",
        "{{WIERZYCIEL_NAZWA}}": normalize_entity_name(data["creditor_name"]) if data.get("creditor_name") else "___",
        "{{WIERZYCIEL_ADRES}}": _join_address(
            data.get("cr_street"), data.get("cr_zip"), data.get("cr_city")
        ),
        "{{RADCA_IMIE_NAZWISKO}}": data.get("assigned_to", "Bartłomieja Przyniczkę"),
        "{{DLUZNIK_NAZWA}}": normalize_entity_name(data["debtor_name"]) if data.get("debtor_name") else "___",
        "{{DLUZNIK_ADRES_ULICA}}": data.get("d_street", "___"),
        "{{DLUZNIK_ADRES_MIASTO}}": _join_zip_city(
            data.get("d_zip"), data.get("d_city")
        ),
        "{{KWOTA_LACZNIE_PLN}}": format_pln(combined_pln),
        "{{KWOTA_GLOWNA_PLN}}": format_pln(principal_pln) if principal_pln > 0 else "0,00",
        "{{KWOTA_REKOMPENSATY_PLN}}": format_pln(total_pln),
        "{{KWOTA_ODSETKI_PLN}}": format_pln(interest_pln),
        "{{ODSETKI_ZAPLACONE}}": odsetki_zaplacone_zdanie(interest_paid_pln),
        "{{KWOTA_ODSETKI_KC_PLN}}": format_pln(civil_interest_pln),
        "{{NUMER_RACHUNKU}}": format_bank_account(data.get("cr_bank")),
        "{{TERMIN_DNI}}": str(variant["deadline_days"]),
        "{{PODSTAWA_ODSETEK}}": podstawa_odsetek(data.get("debtor_type")),
    }

    if not use_table:
        invoice_numbers = data.get("invoice_numbers", [])
        placeholders["{{LISTA_FAKTUR}}"] = ", ".join(invoice_numbers) + "." if invoice_numbers else "___"

    return placeholders


def _replace_placeholders(content: bytes, placeholders: dict[str, str]) -> bytes:
    for placeholder, value in placeholders.items():
        content = content.replace(
            placeholder.encode("utf-8"),
            _xml_escape(_sanitize_placeholder_value(value)).encode("utf-8"),
        )
    return content


def _replace_invoice_list_with_table(content: bytes, invoices_detail: list[dict]) -> bytes:
    table_xml = build_invoice_table_xml(invoices_detail)
    content_str = content.decode("utf-8")

    pattern = r'<w:p[> ][^<]*(?:<(?!/w:p>)[^<]*)*\{\{LISTA_FAKTUR\}\}(?:[^<]|<(?!/w:p>))*</w:p>'
    match = re.search(pattern, content_str, re.DOTALL)
    if match:
        content_str = content_str[:match.start()] + table_xml + content_str[match.end():]
    else:
        content_str = content_str.replace("{{LISTA_FAKTUR}}", "")

    return content_str.encode("utf-8")


def _apply_strategy_variant(content: bytes, strategy: str, variant: dict) -> bytes:
    if strategy == "standard_collect":
        return content

    content = content.replace(
        TEMPLATE_THREAT.encode("utf-8"),
        _xml_escape(variant["threat_paragraph"]).encode("utf-8"),
    )
    return content.replace(
        TEMPLATE_CLOSING.encode("utf-8"),
        _xml_escape(variant["closing_paragraph"]).encode("utf-8"),
    )


def _render_document_xml(content: bytes, data: dict, strategy: str, variant: dict) -> bytes:
    invoices_detail = data.get("invoices_detail")
    if invoices_detail:
        _require_table_matches_principal(data, invoices_detail)
        _require_table_matches_interest(data, invoices_detail)
    # Własny szablon (--template) bez miejsca na dopisek przemilczałby odliczenie
    # zapłaconych odsetek — pismo żądałoby kwoty po odliczeniu bez wyjaśnienia.
    if _interest_paid_value(data) > 0 and b"{{ODSETKI_ZAPLACONE}}" not in content:
        raise ValueError(
            "Szablon nie ma placeholdera {{ODSETKI_ZAPLACONE}}, a są zapłacone "
            "odsetki (total_interest_paid_pln > 0) — pismo przemilczałoby ich "
            "odliczenie. Użyj szablonu wbudowanego w pakiet."
        )
    placeholders = _build_placeholders(data, variant, use_table=bool(invoices_detail))

    content = _replace_placeholders(content, placeholders)
    if invoices_detail:
        content = _replace_invoice_list_with_table(content, invoices_detail)

    return _apply_strategy_variant(content, strategy, variant)


# ---------------------------------------------------------------------------
# Generator — standalone (dane z dict/JSON)
# ---------------------------------------------------------------------------

def fill_template_from_dict(template_path: Path, output_path: Path,
                            data: dict, strategy: str = "standard_collect"):
    """
    Wypełnia template danymi z dict (bez bazy).
    Użyteczne do testowania i do integracji z innymi systemami.

    Wymagane klucze w data:
        creditor_name, cr_street, cr_city, cr_zip, cr_bank,
        debtor_name, d_street, d_city, d_zip,
        total_compensation_pln, assigned_to,
        invoice_numbers (list[str]), invoice_tiers (set[str])

    Raises:
        ValueError: jeśli brakuje wymaganych kluczy lub strategia jest nieznana
        FileNotFoundError: jeśli template nie istnieje
    """
    template_path = Path(template_path)
    _validate_template_input(template_path, data)
    variant = _get_strategy_variant(strategy)

    with tempfile.TemporaryDirectory() as tmpdir:
        tmpdir = Path(tmpdir)
        unpack_dir = tmpdir / "unpacked"

        with zipfile.ZipFile(template_path, "r") as zf:
            zf.extractall(unpack_dir)

        doc_xml_path = unpack_dir / "word" / "document.xml"
        with open(doc_xml_path, "rb") as f:
            content = f.read()

        content = _render_document_xml(content, data, strategy, variant)

        with open(doc_xml_path, "wb") as f:
            f.write(content)

        _repack_docx(unpack_dir, output_path, template_path)

    return output_path


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _format_date(d: date) -> str:
    """Formatuje datę po polsku: '19 marca 2026 r.'"""
    months = {
        1: "stycznia", 2: "lutego", 3: "marca", 4: "kwietnia",
        5: "maja", 6: "czerwca", 7: "lipca", 8: "sierpnia",
        9: "września", 10: "października", 11: "listopada", 12: "grudnia",
    }
    return f"{d.day} {months[d.month]} {d.year} r."


def _join_address(street, zip_code, city):
    """Łączy adres: 'ul. Skarbowa 2/5, 64-100 Leszno'"""
    parts = []
    if street:
        parts.append(street)
    if zip_code and city:
        parts.append(f"{zip_code} {city}")
    elif city:
        parts.append(city)
    return ", ".join(parts) if parts else "___"


def _join_zip_city(zip_code, city):
    """Łączy kod + miasto: '64-100 Leszno'"""
    if zip_code and city:
        return f"{zip_code} {city}"
    return city or zip_code or "___"


def _sanitize_placeholder_value(text: str) -> str:
    """Usuwa sekwencje {{ i }} z wartości wejściowych, zapobiegając kolizji z placeholderami."""
    return text.replace("{{", "").replace("}}", "")


def _xml_escape(text: str) -> str:
    """Escapuje znaki specjalne XML w tekście."""
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&apos;")
    )


def _repack_docx(unpack_dir: Path, output_path: Path, original_path: Path):
    """
    Pakuje rozpakowany katalog z powrotem do .docx.
    Zachowuje kolejność plików z oryginału (Word jest wrażliwy na to).
    """
    # Pobierz oryginalną kolejność plików
    with zipfile.ZipFile(original_path, "r") as orig_zf:
        original_names = orig_zf.namelist()

    # Zbierz wszystkie pliki w katalogu
    all_files = set()
    for root, dirs, files in os.walk(unpack_dir):
        for fname in files:
            full_path = Path(root) / fname
            rel_path = full_path.relative_to(unpack_dir)
            all_files.add(str(rel_path))

    # Zapisz w oryginalnej kolejności + ewentualne nowe pliki
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(output_path, "w", zipfile.ZIP_DEFLATED) as zf:
        # Najpierw oryginalna kolejność
        for name in original_names:
            file_path = unpack_dir / name
            if file_path.exists():
                zf.write(file_path, name)
                all_files.discard(name)

        # Potem ewentualne nowe pliki
        for name in sorted(all_files):
            file_path = unpack_dir / name
            if file_path.exists():
                zf.write(file_path, name)


# ---------------------------------------------------------------------------
# GUS enrichment — nadpisuje nazwę/adres danymi z REGON po NIP
# ---------------------------------------------------------------------------

MISSING_DATA_MARKER = "**[BRAK DANYCH — UZUPEŁNIJ]**"

# (nip_key, field_map) — field_map: klucz GUS → klucz JSON
_GUS_ENRICH_SPEC = [
    ("cr_nip", {
        "name": "creditor_name",
        "street": "cr_street",
        "city": "cr_city",
        "zip": "cr_zip",
    }),
    ("d_nip", {
        "name": "debtor_name",
        "street": "d_street",
        "city": "d_city",
        "zip": "d_zip",
    }),
]


def _enrich_from_gus(data: dict) -> dict:
    """Dla każdego podanego NIP-u woła GUS i nadpisuje pola nazwy/adresu.

    Logika per strona:
    - NIP w JSON i GUS odpowiedział → nadpisz name/street/city/zip danymi z GUS
    - NIP w JSON i GUS padł (3 porażki) lub NIP nie znaleziony → zachowaj
      wartości z JSON, a brakujące uzupełnij MISSING_DATA_MARKER
    - NIP-u brak → zachowaj JSON, brakujące → MISSING_DATA_MARKER
    """
    from demand_generator.gus_lookup import lookup_by_nip, GUSLookupError

    for nip_key, field_map in _GUS_ENRICH_SPEC:
        nip = data.get(nip_key)
        gus = None
        if nip:
            try:
                gus = lookup_by_nip(nip)
                if gus is None:
                    print(
                        f"GUS: NIP {nip} nie znaleziony w REGON — fallback na dane z JSON",
                        file=sys.stderr,
                    )
                else:
                    print(f"GUS: {nip_key}={nip} → {gus['name']}", file=sys.stderr)
            except GUSLookupError as e:
                print(f"GUS: {e} — fallback na dane z JSON", file=sys.stderr)

        for gus_key, json_key in field_map.items():
            if gus and gus.get(gus_key):
                data[json_key] = gus[gus_key]
            elif not data.get(json_key):
                data[json_key] = MISSING_DATA_MARKER

    return data


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="Generator wezwań do zapłaty — Rekompensa.pl (standalone)"
    )
    parser.add_argument(
        "--json", "-j",
        type=str,
        required=True,
        help="Ścieżka do pliku JSON z danymi sprawy",
    )
    parser.add_argument(
        "--template", "-t",
        type=str,
        default=None,
        help="Ścieżka do template .docx (domyślnie: bundled wezwanie_template.docx)",
    )
    parser.add_argument(
        "--output", "-o",
        type=str,
        default="wezwanie_output.docx",
        help="Ścieżka wyjściowa .docx (domyślnie: wezwanie_output.docx)",
    )
    parser.add_argument(
        "--strategy", "-s",
        choices=list(DEMAND_VARIANTS.keys()),
        default="standard_collect",
        help="Wariant tonalny (domyślnie: standard_collect)",
    )

    args = parser.parse_args()

    # Wczytaj JSON
    json_path = Path(args.json)
    if not json_path.exists():
        print(f"ERROR: JSON file not found: {json_path}", file=sys.stderr)
        sys.exit(1)

    with open(json_path, "r", encoding="utf-8") as f:
        data = json.load(f)

    from demand_generator import DEFAULT_TEMPLATE
    template = Path(args.template) if args.template else DEFAULT_TEMPLATE
    output = Path(args.output)

    # GUS enrichment: nadpisuje creditor/debtor name+address jeśli podano cr_nip/d_nip
    data = _enrich_from_gus(data)

    try:
        fill_template_from_dict(template, output, data, strategy=args.strategy)
    except (ValueError, FileNotFoundError) as e:
        print(f"ERROR: {e}", file=sys.stderr)
        sys.exit(1)

    # Podsumowanie
    principal = Decimal(str(data.get("total_principal_pln", 0)))
    comp = Decimal(str(data.get("total_compensation_pln", 0)))
    interest = Decimal(str(data.get("total_interest_pln", 0)))
    interest_paid = Decimal(str(data.get("total_interest_paid_pln") or 0))
    civil_interest = Decimal(str(data.get("total_civil_interest_pln", 0)))
    total = principal + comp + interest + civil_interest
    print(f"Wezwanie wygenerowane: {output}")
    print(f"  Wierzyciel: {data.get('creditor_name', '?')}")
    print(f"  Dłużnik: {data.get('debtor_name', '?')}")
    if principal > 0:
        print(f"  Należność główna: {format_pln(principal)} PLN")
    print(f"  Rekompensaty: {format_pln(comp)} PLN")
    print(f"  Odsetki (art. 7): {format_pln(interest)} PLN")
    if interest_paid > 0:
        print(f"  Odsetki zapłacone przed wezwaniem (odliczone): {format_pln(interest_paid)} PLN")
    if civil_interest > 0:
        print(f"  Odsetki od rekompensaty (art. 481 § 2 KC): {format_pln(civil_interest)} PLN")
    print(f"  Łącznie: {format_pln(total)} PLN")
    print(f"  Strategia: {args.strategy}")
    print(f"  Termin: {DEMAND_VARIANTS[args.strategy]['deadline_days']} dni")


if __name__ == "__main__":
    main()
