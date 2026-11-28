"""Shared transaction feature contract (txn-features-v1).

This module is the serving-side reference implementation. It uses only fields the
transaction API accepts (account_id, amount_minor, currency, merchant_category,
occurred_at) plus the same account's earlier transactions. ml/features.py computes
the identical features in bulk for training; tests/test_features.py checks parity.

History rules:
- Same merchant tenant and account only (account IDs are merchant-scoped).
- Whole-second resolution. Strictly earlier second; same-second transactions are not history.
- Window [t - window, t): a transaction exactly `window` seconds old is included.
- Nothing older than HISTORY_SECONDS is needed. Labels are never used as features.
"""

import math
from dataclasses import dataclass
from datetime import datetime

FEATURE_SCHEMA_VERSION = "txn-features-v1"
# The training dataset is US-dollar denominated. Other currencies are out of scope.
SUPPORTED_CURRENCIES = ("USD",)
WINDOW_SECONDS = {"1h": 3600, "24h": 86400, "7d": 7 * 86400, "30d": 30 * 86400}
HISTORY_SECONDS = WINDOW_SECONDS["30d"]
OTHER_CATEGORY = "__other__"

NUMERIC_FEATURES = (
    "amount_log",
    "prior_count_1h",
    "prior_count_24h",
    "prior_count_7d",
    "prior_count_30d",
    "prior_amount_24h_log",
    "prior_same_category_count_30d",
    "log_seconds_since_prior",
    "amount_to_prior_mean_30d_log",
    "has_prior_30d",
)


@dataclass(frozen=True)
class PriorTransaction:
    occurred_at: datetime
    amount_minor: int
    merchant_category: str


def compute_features(
    amount_minor: int,
    merchant_category: str,
    occurred_at: datetime,
    history: list[PriorTransaction],
) -> dict[str, float]:
    """Return numeric features for one transaction from its account history."""
    if occurred_at.tzinfo is None or any(prior.occurred_at.tzinfo is None for prior in history):
        raise ValueError("Timestamps must be timezone-aware")
    # The contract uses whole-second resolution (the training data has no sub-second times).
    now = math.floor(occurred_at.timestamp())
    ages = []
    for prior in history:
        age = now - math.floor(prior.occurred_at.timestamp())
        if 0 < age <= HISTORY_SECONDS:
            ages.append((age, prior))

    def within(window):
        return [prior for age, prior in ages if age <= WINDOW_SECONDS[window]]

    recent_30d = within("30d")
    features = {
        "amount_log": math.log1p(amount_minor),
        "prior_count_1h": float(len(within("1h"))),
        "prior_count_24h": float(len(within("24h"))),
        "prior_count_7d": float(len(within("7d"))),
        "prior_count_30d": float(len(recent_30d)),
        "prior_amount_24h_log": math.log1p(sum(prior.amount_minor for prior in within("24h"))),
        "prior_same_category_count_30d": float(
            sum(prior.merchant_category == merchant_category for prior in recent_30d)
        ),
    }
    if recent_30d:
        newest_age = min(age for age, _ in ages)
        mean_amount = sum(prior.amount_minor for prior in recent_30d) / len(recent_30d)
        features["log_seconds_since_prior"] = math.log1p(newest_age)
        features["amount_to_prior_mean_30d_log"] = math.log(amount_minor / mean_amount)
        features["has_prior_30d"] = 1.0
    else:
        # No usable history: fixed, documented values instead of fitted imputation.
        features["log_seconds_since_prior"] = math.log1p(HISTORY_SECONDS)
        features["amount_to_prior_mean_30d_log"] = 0.0
        features["has_prior_30d"] = 0.0
    return {name: features[name] for name in NUMERIC_FEATURES}


def encode(features: dict[str, float], merchant_category: str, categories: list[str]) -> list[float]:
    """Order numeric features and one-hot the category with a training-fitted vocabulary."""
    category = merchant_category if merchant_category in categories else OTHER_CATEGORY
    return [features[name] for name in NUMERIC_FEATURES] + [
        1.0 if category == known else 0.0 for known in categories
    ]


def feature_names(categories: list[str]) -> list[str]:
    return list(NUMERIC_FEATURES) + [f"category={name}" for name in categories]
