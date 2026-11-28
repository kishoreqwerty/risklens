"""Model loading and assessment validation without a database."""

import json
import shutil
from datetime import UTC, datetime
from types import SimpleNamespace

import numpy as np
import pytest
from pydantic import ValidationError

from app.model_policy import PolicyConfig, apply_policy
from app.schemas import Decision, ModelAssessment, TransactionInput
from app.scoring import ModelService
from app.settings import Settings


def settings(**overrides):
    return Settings(
        database_url="postgresql://unused/unused",
        merchant_api_keys={"scoring-merchant": "scoring-only-key-at-least-24"},
        _env_file=None,
        **overrides,
    )


def test_not_configured_is_unavailable():
    service = ModelService.from_settings(settings())
    assert service.bundle is None
    assert service.unavailable_reason == "MODEL_NOT_CONFIGURED"


def test_blank_environment_values_mean_unset(monkeypatch):
    monkeypatch.setenv("MODEL_BUNDLE_PATH", "")
    monkeypatch.setenv("MODEL_FRAUD_REVIEW_THRESHOLD", "")
    loaded = settings()
    assert loaded.model_bundle_path is None
    assert loaded.model_fraud_review_threshold is None


def test_loads_once_with_manifest_thresholds(model_bundles):
    service = ModelService.from_settings(settings(model_bundle_path=model_bundles["v1"]))
    assert service.bundle.version == "test-model-v1"
    assert service.policy.fraud_review_threshold == 0.5
    assert service.policy.anomaly_review_threshold == 10.0
    assert service.policy.anomaly_policy_enabled is False


def test_configured_thresholds_override_manifest(model_bundles):
    service = ModelService.from_settings(
        settings(model_bundle_path=model_bundles["v1"], model_fraud_review_threshold=0.25,
                 model_anomaly_review_threshold=0.4)
    )
    assert (service.policy.fraud_review_threshold, service.policy.anomaly_review_threshold) == (0.25, 0.4)


def copy_bundle(source, target):
    shutil.copytree(source, target)
    return target


@pytest.mark.parametrize(
    "corrupt",
    [
        lambda d: (d / "xgboost.json").write_text("{}"),  # checksum mismatch
        lambda d: edit_manifest(d, feature_schema_version="txn-features-v0"),
        lambda d: edit_manifest(d, thresholds={"fraud_review": None, "anomaly_review": 1.0}),
        lambda d: (d / "manifest.json").unlink(),
    ],
)
def test_invalid_bundle_falls_back_or_fails_startup(model_bundles, tmp_path, corrupt):
    directory = copy_bundle(model_bundles["v1"], tmp_path / "bundle")
    corrupt(directory)
    service = ModelService.from_settings(settings(model_bundle_path=directory))
    assert service.bundle is None and service.unavailable_reason == "MODEL_LOAD_FAILED"
    with pytest.raises((ValueError, OSError)):
        ModelService.from_settings(settings(model_bundle_path=directory, model_required=True))


def edit_manifest(directory, **changes):
    path = directory / "manifest.json"
    manifest = json.loads(path.read_text())
    manifest.update(changes)
    path.write_text(json.dumps(manifest))


def test_assessment_never_uses_zero_for_missing_scores():
    with pytest.raises(ValidationError):
        ModelAssessment(status="unavailable", fraud_probability=0.0, fallback_reason="MODEL_NOT_CONFIGURED")
    with pytest.raises(ValidationError):
        ModelAssessment(status="stale_features", anomaly_score=0.0, fallback_reason="X")
    with pytest.raises(ValidationError):
        ModelAssessment(status="invalid_features")  # fallback reason required
    with pytest.raises(ValidationError):
        ModelAssessment(status="scored", model_version="v", feature_schema_version="s",
                        feature_as_of=datetime.now(UTC))  # probability required
    unscored = ModelAssessment(status="unavailable", fallback_reason="MODEL_NOT_CONFIGURED")
    assert unscored.fraud_probability is None and unscored.anomaly_score is None


class _Result:
    def __init__(self, rows):
        self.rows = rows

    def fetchone(self):
        return self.rows[0]

    def fetchall(self):
        return self.rows


class _Connection:
    def execute(self, query, params=None):
        if "statement_timestamp" in query:
            return _Result([{"as_of": datetime.now(UTC)}])
        return _Result([])  # no history


class _ZeroBundle:
    version = "zero-score-test"
    preprocessor = SimpleNamespace(categories=["retail", "__other__"])

    def fraud_probability(self, matrix):
        return np.array([0.0])

    def anomaly_score(self, matrix):
        return np.array([0.0])


def test_successful_zero_scores_stay_zero_not_null():
    # Regression: 0.0 is a legitimate score. Only unavailable scores are null.
    service = ModelService(bundle=_ZeroBundle(), policy=PolicyConfig(0.5, 0.0, True), anomaly_policy_enabled=True)
    request = TransactionInput(external_id="z", account_id="z", amount_minor=100, currency="USD",
                               merchant_category="retail", occurred_at=datetime.now(UTC))
    assessment = service.assess(_Connection(), "merchant", request).assessment
    assert assessment.status == "scored"
    assert assessment.fraud_probability == 0.0 and assessment.fraud_probability is not None
    assert assessment.anomaly_score == 0.0 and assessment.anomaly_score is not None
    dumped = Decision(transaction_id="t", external_id="z", decision="allow", reason_codes=["NO_RULE_TRIGGERED"],
                      rules_version="v", rules_digest="d", created_at=datetime.now(UTC),
                      model_assessment=assessment).model_dump(mode="json")
    assert dumped["model_assessment"]["fraud_probability"] == 0.0
    assert dumped["model_assessment"]["anomaly_score"] == 0.0
    # A zero anomaly score is a real score: with the (non-default) policy enabled and a
    # threshold of 0.0 it escalates, unlike a missing score.
    assert apply_policy("allow", ["NO_RULE_TRIGGERED"], 0.0, 0.0, service.policy) == ("review", ["ANOMALY_ONLY_REVIEW"])
    assert apply_policy("allow", ["NO_RULE_TRIGGERED"], 0.0, None, service.policy) == ("allow", ["NO_RULE_TRIGGERED"])


def test_dev_merchants_merge_without_overriding(monkeypatch):
    # pydantic-settings deep-merges dict settings with the environment; isolate from the
    # service's keys and compare names only so key values never appear in assertion output.
    monkeypatch.delenv("MERCHANT_API_KEYS", raising=False)
    loaded = settings(dev_merchant_api_keys={"dataset-replay-dev": "replay-only-key-at-least-24"})
    assert sorted(loaded.merchant_api_keys) == ["dataset-replay-dev", "scoring-merchant"]
    assert loaded.merchant_api_keys["scoring-merchant"] == "scoring-only-key-at-least-24"
    with pytest.raises(ValidationError):
        settings(dev_merchant_api_keys={"scoring-merchant": "another-key-of-at-least-24"})
    with pytest.raises(ValidationError):
        settings(dev_merchant_api_keys={"replay": "scoring-only-key-at-least-24"})  # duplicate key value
