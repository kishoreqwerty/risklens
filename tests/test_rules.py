from datetime import UTC, datetime
from pathlib import Path

import pytest

from app.rules import Rules
from app.schemas import TransactionInput


@pytest.mark.parametrize(
    "amount,currency,category,expected",
    [
        (99999, "USD", "retail", "allow"),
        (100000, "USD", "retail", "review"),
        (500000, "USD", "retail", "block"),
        (100, "EUR", "retail", "review"),
        (100, "USD", "demo_high_risk", "review"),
    ],
)
def test_rule_boundaries(amount, currency, category, expected):
    rules = Rules.load(Path("config/rules.json"))
    transaction = TransactionInput(
        external_id="one",
        account_id="one",
        amount_minor=amount,
        currency=currency,
        merchant_category=category,
        occurred_at=datetime.now(UTC),
    )
    assert rules.evaluate(transaction)[0] == expected
