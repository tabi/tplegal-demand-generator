#!/usr/bin/env python3
"""
Odsetki zapłacone przed wezwaniem (noty odsetkowe) — odliczenie od odsetek art. 7.

Zgłoszenie z 11.12.2026: wierzyciel wystawił dłużnikowi noty odsetkowe, dłużnik
je zapłacił, a wezwanie żądało tych odsetek drugi raz — kalkulator nie miał pola
na zapłacone odsetki. Obejście (ręczne pomniejszenie interest_pln w JSON-ie)
dawało w tabeli 0,00 zł bez słowa wyjaśnienia w piśmie.

Kontrakt (0.9.0):
- wejście: `interest_paid_pln` przy fakturze, domyślnie 0;
- wynik: `interest` (naliczone), `interest_paid`, `interest_outstanding`
  (do zapłaty); `total_interest_pln` = suma PO odliczeniu, osobno
  `total_interest_paid_pln`;
- zapłacono więcej, niż naliczono → błąd (bramka stopu nr 3);
- przypisanie noty do faktur robi użytkownik — narzędzie go nie zgaduje.

Dane SYNTETYCZNE (repo publiczne). Kwoty oczekiwane policzone RĘCZNIE:
    termin 10.02.2026 (wtorek), zapłata 10.05.2026, 89 dni, stawka H1 2026 = 14,00%
    9 974,67 × 14% × 89/365 = 340,51
    1 989,00 × 14% × 89/365 =  67,90
       84,52 × 14% × 89/365 =   2,89
    5 214,14 × 14% × 89/365 = 178,00   (177,995 → w górę)
    10 000,00 × 14% × 89/365 = 341,37
"""

import json
import re
import zipfile
from datetime import date
from decimal import Decimal
from unittest.mock import patch

import pytest

from demand_generator import DEFAULT_TEMPLATE
from demand_generator.calc import calculate_batch, calculate_invoice
from demand_generator.generator import fill_template_from_dict

EUR = Decimal("4.30")
DUE = date(2026, 2, 10)
PAID = date(2026, 5, 10)
GROSS = Decimal("10000")  # odsetki 341,37


def _przyklad_ze_zgloszenia():
    """Odsetki naliczone razem 589,30 zł, zapłacone noty 340,51 + 67,90 + 2,89 = 411,30 zł."""
    return [
        {"invoice_number": "FV/1", "gross": Decimal("9974.67"), "due_date": DUE,
         "payment_date": PAID, "interest_paid_pln": Decimal("340.51")},
        {"invoice_number": "FV/2", "gross": Decimal("1989.00"), "due_date": DUE,
         "payment_date": PAID, "interest_paid_pln": Decimal("67.90")},
        {"invoice_number": "FV/3", "gross": Decimal("84.52"), "due_date": DUE,
         "payment_date": PAID, "interest_paid_pln": Decimal("2.89")},
        {"invoice_number": "FV/4", "gross": Decimal("5214.14"), "due_date": DUE,
         "payment_date": PAID},
    ]


# ═══════════════════════════════════════════════════════════════════════
# Kalkulator — calculate_invoice
# ═══════════════════════════════════════════════════════════════════════

@patch("demand_generator.calc.get_nbp_eur_rate", return_value=EUR)
class TestCalculateInvoiceOdsetkiZaplacone:
    def test_brak_pola_wynik_jak_dotad(self, _):
        r = calculate_invoice(GROSS, DUE, PAID)
        assert r["interest"] == Decimal("341.37")
        assert r["interest_paid"] == Decimal("0")
        assert r["interest_outstanding"] == Decimal("341.37")
        assert r["total_pln"] == r["compensation"]["comp_pln"] + Decimal("341.37")

    def test_czesciowe_odliczenie(self, _):
        r = calculate_invoice(GROSS, DUE, PAID, interest_paid=Decimal("100.00"))
        assert r["interest"] == Decimal("341.37")  # naliczone — bez zmian
        assert r["interest_paid"] == Decimal("100.00")
        assert r["interest_outstanding"] == Decimal("241.37")
        assert r["total_pln"] == r["compensation"]["comp_pln"] + Decimal("241.37")

    def test_pelne_odliczenie_daje_zero(self, _):
        r = calculate_invoice(GROSS, DUE, PAID, interest_paid=Decimal("341.37"))
        assert r["interest_outstanding"] == Decimal("0.00")
        assert r["total_pln"] == r["compensation"]["comp_pln"]

    def test_odliczenie_nie_rusza_rekompensaty_ani_odsetek_kc(self, _):
        bez = calculate_invoice(GROSS, DUE, PAID, cutoff_date=date(2026, 12, 11))
        z = calculate_invoice(
            GROSS, DUE, PAID, cutoff_date=date(2026, 12, 11),
            interest_paid=Decimal("341.37"),
        )
        assert z["compensation"] == bez["compensation"]
        assert z["civil_interest"] == bez["civil_interest"]

    def test_nadplata_odsetek_to_blad(self, _):
        with pytest.raises(ValueError, match="przekracza"):
            calculate_invoice(GROSS, DUE, PAID, interest_paid=Decimal("341.38"))

    def test_zaplacone_odsetki_przy_fakturze_w_terminie_to_blad(self, _):
        """Faktura bez opóźnienia nie ma odsetek — nota przypisana do złej faktury."""
        with pytest.raises(ValueError, match="przekracza"):
            calculate_invoice(GROSS, DUE, date(2026, 2, 1), interest_paid=Decimal("5.00"))

    def test_ujemne_odsetki_zaplacone_to_blad(self, _):
        with pytest.raises(ValueError, match="ujemn"):
            calculate_invoice(GROSS, DUE, PAID, interest_paid=Decimal("-1.00"))

    def test_kwota_z_wiecej_niz_dwoma_miejscami_to_blad(self, _):
        with pytest.raises(ValueError, match="grosz"):
            calculate_invoice(GROSS, DUE, PAID, interest_paid=Decimal("10.005"))

    def test_faktura_przedawniona_nie_blokuje_wezwania(self, _):
        """Przedawniona faktura wypada z pisma — jej nota nie ma czego blokować."""
        r = calculate_invoice(
            Decimal("5000"), date(2020, 1, 1), date(2020, 3, 1),
            lawsuit_date=date(2026, 3, 1), interest_paid=Decimal("50.00"),
        )
        assert r["prescription_status"] == "PRZEDAWNIONE"
        assert r["interest_outstanding"] == Decimal("0")
        assert r["total_pln"] == Decimal("0")

    @pytest.mark.parametrize("wartosc", ["", False, "NaN", "abc"])
    def test_nieczytelna_kwota_to_blad_a_nie_zero(self, _, wartosc):
        with pytest.raises(ValueError, match="Zapłacone odsetki"):
            calculate_invoice(GROSS, DUE, PAID, interest_paid=wartosc)

    def test_odliczenie_razem_z_wplatami_czesciowymi(self, _):
        r = calculate_invoice(
            GROSS, DUE, PAID,
            payments=[{"date": date(2026, 3, 10), "amount": Decimal("6000")}],
            interest_paid=Decimal("0.99"),
        )
        assert r["interest"] == Decimal("200.99")  # 64,44 + 136,55 (test_wplaty_czesciowe)
        assert r["interest_outstanding"] == Decimal("200.00")
        assert r["outstanding_pln"] == Decimal("4000")


# ═══════════════════════════════════════════════════════════════════════
# Kalkulator — calculate_batch
# ═══════════════════════════════════════════════════════════════════════

@patch("demand_generator.calc.get_nbp_eur_rate", return_value=EUR)
class TestCalculateBatchOdsetkiZaplacone:
    def test_przyklad_ze_zgloszenia(self, _):
        r = calculate_batch(_przyklad_ze_zgloszenia())
        naliczone = sum(inv["interest"] for inv in r["invoices"])
        assert naliczone == Decimal("589.30")
        assert r["total_interest_paid_pln"] == Decimal("411.30")
        assert r["total_interest_pln"] == Decimal("178.00")
        assert [inv["interest_outstanding"] for inv in r["invoices"]] == [
            Decimal("0.00"), Decimal("0.00"), Decimal("0.00"), Decimal("178.00"),
        ]

    def test_wps_i_oplata_licza_sie_po_odliczeniu(self, _):
        r = calculate_batch(_przyklad_ze_zgloszenia())
        assert r["total_claim_pln"] == r["total_compensation_pln"] + Decimal("178.00")
        assert r["wps"] == r["total_claim_pln"]

    def test_brak_pola_w_calym_batchu(self, _):
        invoices = [
            {"invoice_number": "FV/1", "gross": GROSS, "due_date": DUE, "payment_date": PAID},
        ]
        r = calculate_batch(invoices)
        assert r["total_interest_paid_pln"] == Decimal("0.00")
        assert r["total_interest_pln"] == Decimal("341.37")

    def test_przedawniona_nie_wchodzi_do_sumy_zaplaconych(self, _):
        invoices = _przyklad_ze_zgloszenia() + [
            {"invoice_number": "FV/old", "gross": Decimal("5000"), "due_date": date(2020, 1, 1),
             "payment_date": date(2020, 3, 1), "interest_paid_pln": Decimal("50.00")},
        ]
        r = calculate_batch(invoices, lawsuit_date=date(2026, 3, 1))
        assert r["prescribed_count"] == 1
        assert r["total_interest_paid_pln"] == Decimal("411.30")


# ═══════════════════════════════════════════════════════════════════════
# CLI — calc-rekompensa
# ═══════════════════════════════════════════════════════════════════════

class TestCliOdsetkiZaplacone:
    """Ścieżka pracownika: JSON → calc-rekompensa → stdout."""

    def _run(self, tmp_path, monkeypatch, capsys, invoices):
        import demand_generator.calc_cli as calc_cli

        json_file = tmp_path / "invoices.json"
        json_file.write_text(
            json.dumps({"invoices": invoices, "debtor_type": "private"}),
            encoding="utf-8",
        )
        monkeypatch.setattr("demand_generator.calc.get_nbp_eur_rate", lambda d: EUR)
        monkeypatch.setattr("sys.argv", ["calc-rekompensa", "--json", str(json_file)])
        code = 0
        try:
            calc_cli.main()
        except SystemExit as e:
            code = e.code if e.code is not None else 0
        cap = capsys.readouterr()
        return code, cap.out, cap.err

    def _inv(self, **extra):
        return {"invoice_number": "FV/1", "gross": 10000, "due_date": "2026-02-10",
                "payment_date": "2026-05-10", **extra}

    def test_odliczenie_w_wyniku(self, tmp_path, monkeypatch, capsys):
        code, out, _ = self._run(tmp_path, monkeypatch, capsys, [
            self._inv(interest_paid_pln=100.00),
        ])
        assert code == 0
        r = json.loads(out)
        assert r["total_interest_pln"] == 241.37
        assert r["total_interest_paid_pln"] == 100.00
        inv = r["invoices"][0]
        assert (inv["interest"], inv["interest_paid"], inv["interest_outstanding"]) == (
            341.37, 100.00, 241.37,
        )

    def test_brak_pola_wynik_jak_dotad(self, tmp_path, monkeypatch, capsys):
        code, out, _ = self._run(tmp_path, monkeypatch, capsys, [self._inv()])
        assert code == 0
        r = json.loads(out)
        assert r["total_interest_pln"] == 341.37
        assert r["total_interest_paid_pln"] == 0

    def test_null_to_brak_pola(self, tmp_path, monkeypatch, capsys):
        code, out, _ = self._run(tmp_path, monkeypatch, capsys, [
            self._inv(interest_paid_pln=None),
        ])
        assert code == 0
        assert json.loads(out)["total_interest_pln"] == 341.37

    def test_nadplata_konczy_bledem(self, tmp_path, monkeypatch, capsys):
        code, out, err = self._run(tmp_path, monkeypatch, capsys, [
            self._inv(interest_paid_pln=400.00),
        ])
        assert code == 1
        assert out == ""
        assert "ERROR" in err and "przekracza" in err

    def test_nieczytelna_kwota_konczy_bledem(self, tmp_path, monkeypatch, capsys):
        code, out, err = self._run(tmp_path, monkeypatch, capsys, [
            self._inv(interest_paid_pln="340,51 zł"),
        ])
        assert code == 1
        assert out == ""
        assert "interest_paid_pln" in err

    @pytest.mark.parametrize("klucz", [
        "interest_paid", "interestPaidPln", "interest-paid-pln", "odsetki_zaplacone",
    ])
    def test_zapłacone_odsetki_pod_nieczytanym_kluczem_to_blad(
        self, tmp_path, monkeypatch, capsys, klucz,
    ):
        """Pominięty po cichu klucz = wezwanie o odsetki zapłacone drugi raz."""
        code, out, err = self._run(tmp_path, monkeypatch, capsys, [
            self._inv(**{klucz: 340.51}),
        ])
        assert code == 1
        assert out == ""
        assert klucz in err and "interest_paid_pln" in err

    def test_zapłacone_odsetki_na_najwyzszym_poziomie_to_blad(
        self, tmp_path, monkeypatch, capsys,
    ):
        import demand_generator.calc_cli as calc_cli

        json_file = tmp_path / "invoices.json"
        json_file.write_text(json.dumps({
            "invoices": [self._inv()], "debtor_type": "private",
            "total_interest_paid_pln": 340.51,
        }), encoding="utf-8")
        monkeypatch.setattr("demand_generator.calc.get_nbp_eur_rate", lambda d: EUR)
        monkeypatch.setattr("sys.argv", ["calc-rekompensa", "--json", str(json_file)])
        with pytest.raises(SystemExit) as e:
            calc_cli.main()
        err = capsys.readouterr().err
        assert e.value.code == 1
        assert "total_interest_paid_pln" in err and "przy fakturze" in err


# ═══════════════════════════════════════════════════════════════════════
# Generator — pismo
# ═══════════════════════════════════════════════════════════════════════

ZDANIE = "po uwzględnieniu zapłaconych odsetek w kwocie"


def _detail():
    """Wiersze tabeli = wynik kalkulatora dla _przyklad_ze_zgloszenia()."""
    rows = []
    for nr, gross, paid, outstanding in [
        ("FV/1", 9974.67, 340.51, 0.00),
        ("FV/2", 1989.00, 67.90, 0.00),
        ("FV/3", 84.52, 2.89, 0.00),
        ("FV/4", 5214.14, 0.00, 178.00),
    ]:
        rows.append({
            "invoice_number": nr, "gross_amount": gross, "outstanding_pln": 0.00,
            "due_date": "2026-02-10", "payment_date": "2026-05-10", "delay_days": 89,
            "interest_pln": outstanding, "interest_paid_pln": paid,
            "compensation_pln": 172.00,
        })
    return rows


def _data(**over):
    data = {
        "creditor_name": "WIERZYCIEL TEST",
        "debtor_name": "DŁUŻNIK TEST SP. Z O.O.",
        "total_principal_pln": 0.00,
        "total_compensation_pln": 688.00,
        "total_interest_pln": 178.00,
        "total_interest_paid_pln": 411.30,
        "total_civil_interest_pln": 21.47,
        "invoices_detail": _detail(),
    }
    data.update(over)
    return data


def _text(path) -> str:
    with zipfile.ZipFile(path) as zf:
        xml = zf.read("word/document.xml").decode("utf-8")
    return "".join(re.findall(r"<w:t[^>]*>([^<]*)</w:t>", xml))


class TestPismoOdsetkiZaplacone:
    def test_zdanie_o_zaplaconych_odsetkach(self, tmp_path):
        out = tmp_path / "w.docx"
        fill_template_from_dict(DEFAULT_TEMPLATE, out, _data())
        text = _text(out)
        assert "w kwocie 178,00 zł, po uwzględnieniu zapłaconych odsetek w kwocie 411,30 zł;" in text
        assert "{{" not in text

    def test_bez_zaplaconych_odsetek_bez_zdania(self, tmp_path):
        data = _data()
        del data["total_interest_paid_pln"]
        for row in data["invoices_detail"]:
            del row["interest_paid_pln"]
        data["total_interest_pln"] = sum(r["interest_pln"] for r in data["invoices_detail"])
        out = tmp_path / "w.docx"
        fill_template_from_dict(DEFAULT_TEMPLATE, out, data)
        text = _text(out)
        assert ZDANIE not in text
        assert "w kwocie 178,00 zł;" in text
        assert "{{" not in text

    def test_zero_zaplaconych_bez_zdania(self, tmp_path):
        data = _data(total_interest_paid_pln=0)
        for row in data["invoices_detail"]:
            row["interest_paid_pln"] = 0
        out = tmp_path / "w.docx"
        fill_template_from_dict(DEFAULT_TEMPLATE, out, data)
        assert ZDANIE not in _text(out)

    def test_suma_zaplaconych_niezgodna_z_wierszami_to_blad(self, tmp_path):
        out = tmp_path / "w.docx"
        with pytest.raises(ValueError, match="interest_paid_pln"):
            fill_template_from_dict(DEFAULT_TEMPLATE, out, _data(total_interest_paid_pln=400.00))
        assert not out.exists()

    def test_kolumna_odsetek_z_naliczonych_zamiast_do_zaplaty_to_blad(self, tmp_path):
        """interest_pln w wierszu = interest_outstanding; przepisane `interest`
        (naliczone) dałoby tabelę sprzeczną z kwotą odsetek w pkt 3 pisma."""
        data = _data()
        for row, naliczone in zip(data["invoices_detail"], [340.51, 67.90, 2.89, 178.00]):
            row["interest_pln"] = naliczone
        out = tmp_path / "w.docx"
        with pytest.raises(ValueError, match="Odsetki"):
            fill_template_from_dict(DEFAULT_TEMPLATE, out, data)
        assert not out.exists()

    def test_tabela_z_naliczonych_przy_pominietych_polach_zaplaconych_to_blad(self, tmp_path):
        """Asystent pominął oba pola zapłaconych odsetek i przepisał `interest`
        (naliczone 589,30) do wierszy, a `total_interest_pln` (178,00) do pkt 3 —
        pismo byłoby wewnętrznie sprzeczne, choć zapłaconych „nie ma”."""
        data = _data()
        del data["total_interest_paid_pln"]
        for row, naliczone in zip(data["invoices_detail"], [340.51, 67.90, 2.89, 178.00]):
            del row["interest_paid_pln"]
            row["interest_pln"] = naliczone
        out = tmp_path / "w.docx"
        with pytest.raises(ValueError, match="Odsetki"):
            fill_template_from_dict(DEFAULT_TEMPLATE, out, data)
        assert not out.exists()

    @pytest.mark.parametrize("wartosc", ["", False, "NaN", "abc", 0.004, 10.005])
    def test_nieczytelna_suma_zaplaconych_to_blad(self, tmp_path, wartosc):
        data = _data(total_interest_paid_pln=wartosc, invoices_detail=None)
        out = tmp_path / "w.docx"
        with pytest.raises(ValueError, match="total_interest_paid_pln"):
            fill_template_from_dict(DEFAULT_TEMPLATE, out, data)
        assert not out.exists()

    def test_ujemny_wiersz_znoszacy_sie_w_sumie_to_blad(self, tmp_path):
        """+10 i −10 dają sumę 0 = total — kontrola sum sama tego nie złapie."""
        data = _data(total_interest_paid_pln=0, total_interest_pln=178.00)
        rows = data["invoices_detail"]
        for row in rows:
            row["interest_paid_pln"] = 0
        rows[0]["interest_paid_pln"] = 10.00
        rows[1]["interest_paid_pln"] = -10.00
        out = tmp_path / "w.docx"
        with pytest.raises(ValueError, match="ujemn"):
            fill_template_from_dict(DEFAULT_TEMPLATE, out, data)
        assert not out.exists()

    def test_ujemne_zaplacone_to_blad(self, tmp_path):
        data = _data(total_interest_paid_pln=-1.00, invoices_detail=None)
        out = tmp_path / "w.docx"
        with pytest.raises(ValueError, match="ujemn"):
            fill_template_from_dict(DEFAULT_TEMPLATE, out, data)

    def test_szablon_bez_miejsca_na_zdanie_to_blad(self, tmp_path):
        """Własny szablon bez {{ODSETKI_ZAPLACONE}} przemilczałby odliczenie."""
        tpl = tmp_path / "tpl.docx"
        with zipfile.ZipFile(tpl, "w") as zf:
            zf.writestr(
                "word/document.xml",
                '<?xml version="1.0" encoding="UTF-8"?><w:document '
                'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                "<w:body><w:p><w:r><w:t>{{KWOTA_ODSETKI_PLN}} zł;</w:t></w:r></w:p>"
                "</w:body></w:document>",
            )
        out = tmp_path / "w.docx"
        with pytest.raises(ValueError, match="ODSETKI_ZAPLACONE"):
            fill_template_from_dict(tpl, out, _data(invoices_detail=None))
        assert not out.exists()
