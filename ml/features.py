"""Bulk implementation of the txn-features-v1 contract defined in app/features.py.

Windows are [t - window, t) over the same account. Rows with an identical timestamp are
excluded from each other's history, matching the serving implementation.
"""

import numpy as np
import pandas as pd

from app.features import HISTORY_SECONDS, NUMERIC_FEATURES, WINDOW_SECONDS

# Separates accounts in the composite sort key; must exceed any timestamp + window.
_ACCOUNT_STRIDE = 10**11


def _window_stats(key: np.ndarray, amounts: np.ndarray, window: int):
    """Count and amount sum of earlier rows within `window` seconds, per sorted key."""
    left = np.searchsorted(key, key - window, side="left")
    right = np.searchsorted(key, key, side="left")  # excludes same-timestamp rows
    cumulative = np.concatenate([[0], np.cumsum(amounts, dtype=np.int64)])
    return right - left, cumulative[right] - cumulative[left], right


def build_features(frame: pd.DataFrame) -> pd.DataFrame:
    """Compute numeric features for every row. Input needs account_id, amount_minor,
    merchant_category and timezone-aware occurred_at. Output keeps the input index."""
    seconds = (frame["occurred_at"].dt.tz_convert("UTC") - pd.Timestamp(0, tz="UTC")) // pd.Timedelta(
        seconds=1
    )
    seconds = seconds.to_numpy(dtype=np.int64)
    if seconds.min() < 0 or seconds.max() + HISTORY_SECONDS >= _ACCOUNT_STRIDE:
        raise ValueError("Timestamps outside supported range")
    amounts = frame["amount_minor"].to_numpy(dtype=np.int64)
    accounts = pd.factorize(frame["account_id"], sort=True)[0].astype(np.int64)

    order = np.lexsort((seconds, accounts))
    key = accounts[order] * _ACCOUNT_STRIDE + seconds[order]
    sorted_amounts = amounts[order]
    sorted_seconds = seconds[order]
    out = {}
    for name in ("1h", "24h", "7d", "30d"):
        count, total, right = _window_stats(key, sorted_amounts, WINDOW_SECONDS[name])
        out[f"prior_count_{name}"] = count.astype(float)
        if name == "24h":
            out["prior_amount_24h_log"] = np.log1p(total.astype(float))
        if name == "30d":
            has_prior = count > 0
            newest = sorted_seconds[np.maximum(right - 1, 0)]
            gap = np.where(has_prior, sorted_seconds - newest, HISTORY_SECONDS)
            mean = np.where(has_prior, total / np.maximum(count, 1), 1.0)
            ratio = np.where(has_prior, np.log(sorted_amounts / mean), 0.0)
            out["log_seconds_since_prior"] = np.log1p(gap.astype(float))
            out["amount_to_prior_mean_30d_log"] = ratio
            out["has_prior_30d"] = has_prior.astype(float)
    out["amount_log"] = np.log1p(sorted_amounts.astype(float))
    result = np.empty((len(frame), len(NUMERIC_FEATURES)))
    for column, name in enumerate(NUMERIC_FEATURES):
        if name != "prior_same_category_count_30d":
            result[order, column] = out[name]

    categories = pd.factorize(frame["merchant_category"], sort=True)[0].astype(np.int64)
    group = accounts * 1000 + categories
    if categories.max() >= 1000:
        raise ValueError("Too many categories")
    cat_order = np.lexsort((seconds, group))
    cat_key = group[cat_order] * _ACCOUNT_STRIDE + seconds[cat_order]
    count, _, _ = _window_stats(cat_key, amounts[cat_order], WINDOW_SECONDS["30d"])
    result[cat_order, NUMERIC_FEATURES.index("prior_same_category_count_30d")] = count
    return pd.DataFrame(result, columns=list(NUMERIC_FEATURES), index=frame.index)
