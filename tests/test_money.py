"""Exact money conversion and money-mention checks (no database)."""

import json
from decimal import Decimal
from pathlib import Path

import pytest

from investigation.money import evidence_amounts, money, money_mentions, to_major, unsupported_money_mentions

FIXTURE = json.loads(Path("tests/fixtures/live_run_2026_11_29_draft.json").read_text())


@pytest.mark.parametrize("minor,currency,major", [
    (100000, "USD", "1000.00"),  # regression: the live draft called this "USD 100,000"
    (2500, "USD", "25.00"),  # regression: the live draft called this "USD 2,500"
    (2501, "USD", "25.01"),
    (1, "USD", "0.01"),
    (0, "EUR", "0.00"),
    (25, "JPY", "25"),  # no minor unit
    (1234, "KWD", "1.234"),  # three decimal places
    (Decimal("2500.5"), "USD", "25.005"),  # exact median of two values keeps its extra digit
])
def test_major_units_are_exact(minor, currency, major):
    assert to_major(minor, currency) == major


def test_unknown_currency_is_not_assumed_to_have_two_decimals():
    fields = money(1234, "XYZ")
    assert fields["amount_major"] is None and "not configured" in fields["amount_major_note"]
    assert fields["amount_minor"] == 1234


def test_floats_are_rejected():
    with pytest.raises(TypeError):
        to_major(1000.0, "USD")


def test_money_mentions_are_parsed():
    found = money_mentions("USD 1,000.00 and $25 and 3.50 EUR, 30 days, case 2026")
    assert [(c, v) for c, v, _ in found] == [("USD", Decimal("1000.00")), ("USD", Decimal(25)),
                                            ("EUR", Decimal("3.50"))]


def evidence_from_fixture():
    currency, amounts = FIXTURE["currency"], FIXTURE["amounts_minor"]
    items = [{"data": money(amounts["request"], currency)},
             {"data": {**money(amounts["review_threshold"], currency, "review_threshold_"),
                       **money(amounts["block_threshold"], currency, "block_threshold_")}},
             {"data": {**money(amounts["prior_30d_median"], currency, "prior_30d_median_")}},
             {"data": money(amounts["history_total"], currency, "total_")}]
    items += [{"data": money(value, currency)} for value in amounts["history"]]
    return evidence_amounts(items)


def test_live_run_draft_money_claims_are_flagged_against_authoritative_evidence():
    known = evidence_from_fixture()
    assert ("USD", Decimal("1000.00")) in known and ("USD", Decimal("25.00")) in known
    flagged = unsupported_money_mentions(FIXTURE["draft_texts"], known)
    assert "USD 100,000" in flagged and "USD 2,500" in flagged


def test_corrected_statements_pass_and_check_is_only_about_money():
    known = evidence_from_fixture()
    corrected = ["A USD 1000.00 travel transaction is at or above the USD 1000.00 review threshold.",
                 "Prior transactions were USD 25.00, USD 25.01 and USD 25.02; the median was USD 25.01."]
    assert unsupported_money_mentions(corrected, known) == []
    # A false statement without money passes: this check is not a general fact check.
    assert unsupported_money_mentions(["The cardholder confirmed the purchase."], known) == []
