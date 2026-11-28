import json
from datetime import UTC, datetime, timedelta

import numpy as np
import pandas as pd
import pytest
import xgboost
from sklearn.ensemble import IsolationForest

from ml.dataset import to_contract, verify_files
from ml.evaluate import flag_metrics, threshold_for_budget
from ml.features import build_features
from ml.preprocessing import Preprocessor
from ml.registry import load_bundle, write_bundle


def test_threshold_respects_budget_with_ties():
    scores = np.array([0.9, 0.8, 0.8, 0.8, 0.1, 0.1, 0.1, 0.1, 0.1, 0.1])
    threshold = threshold_for_budget(scores, 0.2)
    assert (scores >= threshold).sum() <= 2
    assert threshold_for_budget(scores, 0.4) == pytest.approx(0.8)


def test_flag_metrics():
    metrics = flag_metrics(np.array([1, 1, 0, 0, 0]), np.array([1, 0, 1, 0, 0]))
    assert metrics["precision"] == 0.5
    assert metrics["recall"] == 0.5
    assert metrics["false_positives_per_1000_legit"] == pytest.approx(1000 / 3)


def source_frame(**overrides):
    values = {
        "trans_date_trans_time": ["2019-01-01 00:00:18", "2019-01-01 00:00:10"],
        "cc_num": ["111", "111"],
        "category": ["misc_net", "grocery_pos"],
        "amt": [4.97, 107.23],
        "trans_num": ["t1", "t2"],
        "is_fraud": [0, 1],
    }
    values.update(overrides)
    return pd.DataFrame(values)


def test_contract_mapping():
    frame = to_contract(source_frame())
    assert frame["event_id"].tolist() == ["t2", "t1"]  # time-ordered
    assert frame["amount_minor"].tolist() == [10723, 497]
    assert str(frame["occurred_at"].dt.tz) == "UTC"


@pytest.mark.parametrize(
    "overrides",
    [{"amt": [4.975, 1.0]}, {"trans_num": ["same", "same"]}, {"is_fraud": [0, 2]}, {"amt": [0.0, 1.0]}],
)
def test_contract_rejects_bad_rows(overrides):
    with pytest.raises(ValueError):
        to_contract(source_frame(**overrides))


def test_dataset_checksum_mismatch(tmp_path):
    (tmp_path / "file.csv").write_text("changed")
    with pytest.raises(ValueError, match="Checksum mismatch"):
        verify_files({"files": {"file.csv": "0" * 64}}, tmp_path)
    with pytest.raises(FileNotFoundError):
        verify_files({"files": {"absent.csv": "0" * 64}}, tmp_path)


@pytest.fixture
def bundle_dir(tmp_path):
    rng = np.random.default_rng(0)
    start = datetime(2024, 1, 1, tzinfo=UTC)
    frame = pd.DataFrame(
        {
            "account_id": rng.choice(["a", "b", "c"], 300),
            "amount_minor": rng.integers(100, 100000, 300),
            "merchant_category": rng.choice(["x", "y"], 300),
            "occurred_at": [start + timedelta(minutes=int(m)) for m in rng.integers(0, 20000, 300)],
        }
    )
    labels = rng.integers(0, 2, 300)
    features = build_features(frame)
    preprocessor = Preprocessor.fit(features, frame.merchant_category)
    matrix = preprocessor.transform(features, frame.merchant_category)
    booster = xgboost.XGBClassifier(n_estimators=5, random_state=0).fit(matrix, labels).get_booster()
    forest = IsolationForest(n_estimators=10, random_state=0).fit(matrix)
    logistic = {"coef": [0.0] * matrix.shape[1], "intercept": 0.0}
    manifest = {"model_version": "test", "feature_names": preprocessor.feature_names}
    write_bundle(tmp_path / "bundle", preprocessor, booster, logistic, forest, manifest)
    return tmp_path / "bundle", matrix, booster, forest


def test_bundle_roundtrip(bundle_dir):
    directory, matrix, booster, forest = bundle_dir
    bundle = load_bundle(directory)
    assert np.allclose(bundle.fraud_probability(matrix), booster.inplace_predict(matrix))
    assert np.allclose(bundle.anomaly_score(matrix), -forest.score_samples(matrix))
    assert np.allclose(bundle.logistic_probability(matrix), 0.5)


def test_tampered_bundle_refused(bundle_dir):
    directory = bundle_dir[0]
    with (directory / "isolation_forest.joblib").open("ab") as file:
        file.write(b"tampered")
    with pytest.raises(ValueError, match="Checksum mismatch"):
        load_bundle(directory)


def test_manifest_path_escape_refused(bundle_dir):
    directory = bundle_dir[0]
    manifest = json.loads((directory / "manifest.json").read_text())
    manifest["artifacts"]["logistic"]["file"] = "../outside.json"
    (directory / "manifest.json").write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match="outside"):
        load_bundle(directory)
