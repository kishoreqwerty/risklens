from datetime import UTC, datetime, timedelta

import numpy as np
import pandas as pd
import pytest

from app.features import FEATURE_SCHEMA_VERSION


@pytest.fixture(autouse=True)
def isolated_model_environment(monkeypatch):
    """Tests set options explicitly; ignore MODEL_* and DEV_MERCHANT_* values from the running service."""
    import os

    for name in [name for name in os.environ if name.startswith(("MODEL_", "DEV_MERCHANT_"))]:
        monkeypatch.delenv(name)


def make_bundle(directory, version, seed=0):
    """Tiny deterministic bundle for tests. Label: amount_minor >= 50000 (not a fraud model)."""
    import xgboost
    from sklearn.ensemble import IsolationForest

    from ml.features import build_features
    from ml.preprocessing import Preprocessor
    from ml.registry import write_bundle

    rng = np.random.default_rng(seed)
    start = datetime(2024, 1, 1, tzinfo=UTC)
    frame = pd.DataFrame(
        {
            "account_id": rng.choice(["a", "b", "c", "d"], 600),
            "amount_minor": rng.integers(100, 200000, 600),
            "merchant_category": rng.choice(["retail", "travel"], 600),
            "occurred_at": [start + timedelta(minutes=int(m)) for m in rng.integers(0, 40000, 600)],
        }
    )
    labels = (frame["amount_minor"] >= 50000).astype(int).to_numpy()
    features = build_features(frame)
    preprocessor = Preprocessor.fit(features, frame["merchant_category"])
    matrix = preprocessor.transform(features, frame["merchant_category"])
    booster = xgboost.XGBClassifier(n_estimators=20, max_depth=2, random_state=seed).fit(matrix, labels).get_booster()
    forest = IsolationForest(n_estimators=20, random_state=seed).fit(matrix)
    manifest = {
        "model_version": version,
        "feature_schema_version": FEATURE_SCHEMA_VERSION,
        "feature_names": preprocessor.feature_names,
        "thresholds": {"fraud_review": 0.5, "anomaly_review": 10.0},
    }
    logistic = {"coef": [0.0] * matrix.shape[1], "intercept": 0.0}
    write_bundle(directory, preprocessor, booster, logistic, forest, manifest)
    return directory


@pytest.fixture(scope="session")
def model_bundles(tmp_path_factory):
    root = tmp_path_factory.mktemp("bundles")
    return {
        "v1": make_bundle(root / "v1", "test-model-v1", seed=0),
        "v2": make_bundle(root / "v2", "test-model-v2", seed=1),
    }
