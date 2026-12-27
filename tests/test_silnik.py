"""Silnik kalkulatora w tym repozytorium jest KOPIĄ — źródło leży w tplegal-tools.

Testy pilnują dwóch rzeczy: że nikt nie poprawił kopii ręcznie i że wejścia tego pakietu
(CLI, generator) nie zmieniły zachowania po przejściu na wspólne pliki.
"""

import hashlib
import json
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import pytest

import demand_generator
from demand_generator import calc_cli
from demand_generator.calc import (
    DebtorType,
    DebtorTypeNotClassifiedError,
    calculate_batch,
)
from demand_generator.generator import _money_value, fill_template_from_dict, podstawa_odsetek

# Z położenia testu, nie z importu: sprawdzamy ten checkout, a nie zainstalowany pakiet.
PAKIET = Path(__file__).resolve().parents[1] / "demand_generator"
EUR = Decimal("4.30")


def test_kopia_silnika_nie_byla_zmieniana_recznie():
    wpisy = dict(
        reversed(linia.split("  ", 1))
        for linia in (PAKIET / "SILNIK.sha256").read_text(encoding="utf-8").splitlines()
    )
    assert set(wpisy) == {"calc.py", "civil_interest.py", "dates.py"}
    for nazwa, suma in wpisy.items():
        assert hashlib.sha256((PAKIET / nazwa).read_bytes()).hexdigest() == suma, (
            f"{nazwa} zmieniony tutaj. Zmień go w tplegal-tools i uruchom tam "
            "python3 -m rekompensa.calculator.sync_silnik --write"
        )


def _cli(tmp_path, monkeypatch, capsys, dane, *flagi):
    plik = tmp_path / "faktury.json"
    plik.write_text(json.dumps(dane), encoding="utf-8")
    monkeypatch.setattr("sys.argv", ["calc-rekompensa", "--json", str(plik), *flagi])
    kod = 0
    with patch("demand_generator.calc.get_nbp_eur_rate", return_value=EUR):
        try:
            calc_cli.main()
        except SystemExit as e:
            kod = e.code
    wyjscie = capsys.readouterr()
    return kod, wyjscie.out, wyjscie.err


def _faktura(termin: date) -> dict:
    return {"invoices": [{"invoice_number": "FV/1", "gross": 1000, "due_date": termin.isoformat()}]}


def test_cli_nadal_liczy_odsetki_kc_do_dzisiaj(tmp_path, monkeypatch, capsys):
    termin = date.today() - timedelta(days=60)
    kod, out, _ = _cli(tmp_path, monkeypatch, capsys, _faktura(termin))
    assert kod == 0
    wynik = json.loads(out)
    with patch("demand_generator.calc.get_nbp_eur_rate", return_value=EUR):
        wzor = calculate_batch(
            [{"gross": Decimal("1000"), "due_date": termin, "payment_date": date.today(), "payments": []}],
            cutoff_date=date.today(),
        )
    assert wynik["total_civil_interest_pln"] == float(wzor["total_civil_interest_pln"]) > 0


def test_bez_dnia_naliczania_odsetki_kc_sa_puste_a_nie_zerowe():
    with patch("demand_generator.calc.get_nbp_eur_rate", return_value=EUR):
        wynik = calculate_batch([
            {"gross": Decimal("1000"), "due_date": date(2026, 6, 10), "payment_date": date(2026, 7, 10)}
        ])
    assert wynik["total_civil_interest_pln"] is None
    assert wynik["invoices"][0]["civil_interest"] is None
    # Pismo z takiego wyniku ma paść z komunikatem, a nie pokazać „0,00 zł”.
    with pytest.raises(ValueError, match="total_civil_interest_pln"):
        _money_value(wynik, "total_civil_interest_pln")


def test_termin_sprzed_tabeli_stawek_kc_zatrzymuje_a_nie_daje_zera(tmp_path, monkeypatch, capsys):
    """Do 0.9.0 leciało tu ciche 0 zł odsetek od rekompensaty."""
    kod, out, err = _cli(tmp_path, monkeypatch, capsys, _faktura(date(2022, 6, 1)))
    assert kod == 1
    assert out == ""
    assert "przed zakresem tabeli stawek" in err


def test_przedawniona_faktura_sprzed_tabeli_nie_blokuje_reszty(tmp_path, monkeypatch, capsys):
    """Z datą pozwu stara faktura wypada jako przedawniona i wynik powstaje."""
    kod, out, _ = _cli(
        tmp_path, monkeypatch, capsys, _faktura(date(2022, 6, 1)),
        "--lawsuit-date", date.today().isoformat(),
    )
    assert kod == 0
    assert json.loads(out)["prescribed_count"] == 1


def test_status_unclassified_nie_jest_odpowiedzia(tmp_path, monkeypatch, capsys):
    """Wspólny enum zna `unclassified` (stan z bazy toru A), ale wejścia go nie przyjmują."""
    dane = _faktura(date(2026, 6, 10)) | {"debtor_type": "unclassified"}
    kod, out, err = _cli(tmp_path, monkeypatch, capsys, dane)
    assert (kod, out) == (1, "")
    assert "nieznany debtor_type" in err
    assert "unclassified" not in calc_cli.DEBTOR_TYPE_CHOICES

    with pytest.raises(ValueError, match="nieznana wartość debtor_type"):
        fill_template_from_dict(
            demand_generator.DEFAULT_TEMPLATE, tmp_path / "x.docx", {"debtor_type": "unclassified"}
        )
    with pytest.raises(ValueError, match="nieoceniony"):
        podstawa_odsetek("unclassified")
    with pytest.raises(DebtorTypeNotClassifiedError):
        calculate_batch([], debtor_type=DebtorType.UNCLASSIFIED)
