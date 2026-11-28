from datetime import UTC, datetime, timedelta

import numpy as np
import pandas as pd
import pytest

from app.features import NUMERIC_FEATURES, PriorTransaction, compute_features, encode
from ml.features import build_features
from ml.preprocessing import Preprocessor

START = datetime(2024, 3, 1, tzinfo=UTC)


def frame_from(rows):
    return pd.DataFrame(
        {
            "account_id": [row[0] for row in rows],
            "amount_minor": [row[1] for row in rows],
            "merchant_category": [row[2] for row in rows],
            "occurred_at": pd.to_datetime([row[3] for row in rows], utc=True),
        }
    )


def serving_features(frame, position):
    row = frame.iloc[position]
    history = [
        PriorTransaction(other.occurred_at.to_pydatetime(), int(other.amount_minor), other.merchant_category)
        for other in frame[frame.account_id == row.account_id].itertuples()
        if other.Index != position
    ]
    return compute_features(
        int(row.amount_minor), row.merchant_category, row.occurred_at.to_pydatetime(), history
    )


def test_window_boundaries_and_ties():
    rows = [
        ("a", 1000, "food", START),
        ("a", 2000, "food", START),  # same second: not each other's history
        ("a", 3000, "travel", START + timedelta(hours=1)),  # exactly 1h old prior is included
        ("a", 4000, "food", START + timedelta(days=30, hours=1)),  # exactly 30d after row 3
        ("a", 5000, "food", START + timedelta(days=61)),  # no history within 30d
        ("b", 7000, "food", START + timedelta(seconds=1)),  # other account never counts
    ]
    frame = frame_from(rows)
    bulk = build_features(frame)
    assert bulk.loc[1, "prior_count_24h"] == 0
    assert bulk.loc[2, "prior_count_1h"] == 2
    assert bulk.loc[3, "prior_count_30d"] == 1
    assert bulk.loc[3, "prior_same_category_count_30d"] == 0
    assert bulk.loc[4, "has_prior_30d"] == 0
    assert bulk.loc[5, "prior_count_30d"] == 0
    assert bulk.loc[2, "amount_to_prior_mean_30d_log"] == pytest.approx(np.log(3000 / 1500))


def test_bulk_matches_serving_on_random_histories():
    rng = np.random.default_rng(3)
    rows = []
    for account in ("a", "b", "c"):
        offset = 0
        for _ in range(150):
            offset += int(rng.choice([0, 1, 59, 3599, 3600, 3601, 86400, rng.integers(1, 400000)]))
            rows.append(
                (account, int(rng.integers(1, 500000)), str(rng.choice(["x", "y", "z"])), START + timedelta(seconds=offset))
            )
    frame = frame_from(rows).sample(frac=1, random_state=1).reset_index(drop=True)  # unsorted input
    bulk = build_features(frame)
    for position in range(len(frame)):
        expected = serving_features(frame, position)
        for name in NUMERIC_FEATURES:
            assert bulk.loc[position, name] == pytest.approx(expected[name], abs=1e-9), (position, name)


def test_sub_second_timestamps_truncate_consistently():
    frame = frame_from([("a", 100, "x", START + timedelta(milliseconds=200)),
                        ("a", 100, "x", START + timedelta(milliseconds=900))])
    bulk = build_features(frame)
    assert bulk.loc[1, "prior_count_1h"] == 0
    assert serving_features(frame, 1)["prior_count_1h"] == 0


def test_naive_timestamp_rejected():
    with pytest.raises(ValueError):
        compute_features(100, "x", datetime(2024, 1, 1), [])


def test_preprocessor_unknown_category_and_roundtrip():
    frame = frame_from([("a", 100, "x", START), ("a", 200, "y", START + timedelta(hours=2))])
    features = build_features(frame)
    preprocessor = Preprocessor.fit(features, frame.merchant_category)
    assert preprocessor.categories == ["x", "y", "__other__"]
    restored = Preprocessor.from_json(preprocessor.to_json())
    unseen = pd.Series(["demo_retail", "x"])
    matrix = restored.transform(features, unseen)
    assert matrix[0, -3:].tolist() == [0.0, 0.0, 1.0]
    row = encode(features.iloc[0].to_dict(), "demo_retail", restored.categories)
    assert row == pytest.approx(matrix[0].tolist())
