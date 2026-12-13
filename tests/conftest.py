from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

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


class PooledConnectionProxy:
    """Wraps one real borrow from the API's connection pool so a test can intercept execute().

    Entering and leaving delegate to the pool's own context manager, so commit, rollback and the
    return to the pool happen exactly as in the application.
    """

    def __init__(self, borrow):
        self._borrow = borrow()

    def __enter__(self):
        self.connection = self._borrow.__enter__()
        return self

    def __exit__(self, kind, value, traceback):
        return self._borrow.__exit__(kind, value, traceback)

    def execute(self, query, *args, **kwargs):
        return self.connection.execute(query, *args, **kwargs)

    def __getattr__(self, name):  # transaction(), commit(), info, ...
        return getattr(self.connection, name)


@pytest.fixture
def pooled_connections(monkeypatch):
    """Route a test client's database borrows through a factory (fault injection for pooled requests).

    route(client, factory): every pool.connection() call in that app becomes factory(borrow), where
    borrow() returns the real pooled context manager. route() returns the original method for direct
    borrows. Proxy is the base class above.
    """

    def route(client, factory):
        pool = client.app.state.db_pool
        real = pool.connection
        monkeypatch.setattr(pool, "connection", lambda *args, **kwargs: factory(lambda: real(*args, **kwargs)))
        return real

    return SimpleNamespace(route=route, Proxy=PooledConnectionProxy)


def make_bundle(directory, version, seed=0, label_minor=50000):
    """Tiny deterministic bundle for tests. Label: amount_minor >= label_minor (not a fraud model)."""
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
    labels = (frame["amount_minor"] >= label_minor).astype(int).to_numpy()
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
