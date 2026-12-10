import pytest

from inventory.ledger import Ledger
from inventory.money import format_cents, to_cents
from inventory.report import grand_total, summary


def test_report_totals_are_exact():
    ledger = Ledger()
    ledger.record("pen", 100, "0.29")
    ledger.record("ink", 3, "19.99")
    assert summary(ledger) == {"ink": "59.97", "pen": "29.00"}
    assert grand_total(ledger) == "88.97"


def test_refunds_reduce_the_total():
    ledger = Ledger()
    ledger.record("cup", 3, "2.50")
    ledger.record("cup", 1, "2.50", "refund")
    assert summary(ledger) == {"cup": "5.00"}


def test_entries_keep_the_quantity_as_given():
    ledger = Ledger()
    ledger.record("cup", 2, "1.00", "refund")
    assert [(e.qty, e.kind) for e in ledger.entries("cup")] == [(2, "refund")]


def test_negative_totals_are_formatted():
    ledger = Ledger()
    ledger.record("mug", 1, "0.05", "refund")
    ledger.record("bowl", 1, "1.50", "refund")
    assert summary(ledger) == {"bowl": "-1.50", "mug": "-0.05"}
    assert grand_total(ledger) == "-1.55"


def test_half_cents_round_away_from_zero():
    assert to_cents("1.005") == 101 and to_cents("-1.005") == -101
    assert to_cents("0.5") == 50 and to_cents("-3") == -300
    assert format_cents(-150) == "-1.50" and format_cents(7) == "0.07"


def test_bad_kind_and_quantity_are_rejected():
    ledger = Ledger()
    with pytest.raises(ValueError):
        ledger.record("pen", 1, "1.00", "gift")
    with pytest.raises(ValueError):
        ledger.record("pen", 0, "1.00")
    assert ledger.skus() == []
