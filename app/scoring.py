"""Request-time model scoring for txn-features-v1.

The bundle is loaded and validated once per service process (ModelService.from_settings,
called by create_app). Request handlers only read history and run inference.

History source before Redis (Phase 3): the merchant's own earlier transactions in the
PostgreSQL transactions table, read inside the request's database transaction.
feature_as_of is the database statement timestamp taken immediately before the history
query, so the history contains every transaction committed before feature_as_of. Only
rows with occurred_at in [floor(t) - 30 days, floor(t)) are read; same-second rows and
later events are excluded, matching the training contract. Nothing is invented: any
condition that would make features incomplete or wrong produces a rule-only fallback.
"""

import logging
import math
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import numpy as np

from app.features import (
    FEATURE_SCHEMA_VERSION,
    HISTORY_SECONDS,
    OTHER_CATEGORY,
    SUPPORTED_CURRENCIES,
    PriorTransaction,
    compute_features,
    encode,
    feature_names,
)
from app.model_policy import PolicyConfig
from app.schemas import ModelAssessment, TransactionInput

log = logging.getLogger("risklens.scoring")


class BundleValidationError(ValueError):
    pass


@dataclass(frozen=True)
class ScoringOutcome:
    assessment: ModelAssessment
    features: dict[str, float] | None = None


def load_serving_bundle(path):
    """Load a bundle (checksums verified by ml.registry) and check it can serve this contract."""
    from ml.registry import load_bundle  # imported only when a bundle is configured

    bundle = load_bundle(path)
    categories = bundle.preprocessor.categories
    names = feature_names(categories)
    if bundle.manifest.get("feature_schema_version") != FEATURE_SCHEMA_VERSION:
        raise BundleValidationError("Bundle feature schema does not match the serving contract")
    if not categories or categories[-1] != OTHER_CATEGORY or bundle.preprocessor.feature_names != names:
        raise BundleValidationError("Bundle feature names do not match the serving contract")
    if bundle.booster.num_features() != len(names):
        raise BundleValidationError("XGBoost feature count does not match the preprocessor")
    if getattr(bundle.isolation_forest, "n_features_in_", None) != len(names):
        raise BundleValidationError("Isolation Forest feature count does not match the preprocessor")
    # One request scores one row: avoid spawning thread pools per request.
    bundle.booster.set_param({"nthread": 1})
    bundle.isolation_forest.n_jobs = 1
    probe = np.array([encode(compute_features(100, OTHER_CATEGORY, datetime.now(UTC), []), OTHER_CATEGORY,
                             categories)])
    probability = float(bundle.fraud_probability(probe)[0])
    anomaly = float(bundle.anomaly_score(probe)[0])
    if not (math.isfinite(probability) and 0 <= probability <= 1 and math.isfinite(anomaly)):
        raise BundleValidationError("Bundle produced invalid scores on a probe row")
    return bundle


def manifest_threshold(manifest: dict, name: str) -> float:
    value = manifest.get("thresholds", {}).get(name)
    if not isinstance(value, int | float) or not math.isfinite(value):
        raise BundleValidationError(f"Bundle manifest has no finite {name} threshold")
    return float(value)


class ModelService:
    def __init__(self, bundle=None, policy: PolicyConfig | None = None, unavailable_reason: str | None = None,
                 max_lag_seconds: int = 60, history_max_rows: int = 2000, anomaly_policy_enabled: bool = False):
        self.bundle = bundle
        self.policy = policy
        self.unavailable_reason = unavailable_reason
        self.max_lag_seconds = max_lag_seconds
        self.history_max_rows = history_max_rows
        self.anomaly_policy_enabled = anomaly_policy_enabled

    @classmethod
    def from_settings(cls, settings):
        options = {
            "max_lag_seconds": settings.model_feature_max_lag_seconds,
            "history_max_rows": settings.model_history_max_rows,
            "anomaly_policy_enabled": settings.model_anomaly_policy_enabled,
        }
        if settings.model_bundle_path is None:
            log.info("No model bundle configured; decisions are rule-only")
            return cls(unavailable_reason="MODEL_NOT_CONFIGURED", **options)
        try:
            bundle = load_serving_bundle(settings.model_bundle_path)
            fraud = settings.model_fraud_review_threshold
            anomaly = settings.model_anomaly_review_threshold
            policy = PolicyConfig(
                fraud_review_threshold=fraud if fraud is not None else manifest_threshold(bundle.manifest,
                                                                                         "fraud_review"),
                anomaly_review_threshold=anomaly if anomaly is not None else manifest_threshold(bundle.manifest,
                                                                                               "anomaly_review"),
                anomaly_policy_enabled=settings.model_anomaly_policy_enabled,
            )
            if not 0 < policy.fraud_review_threshold < 1 or not math.isfinite(policy.anomaly_review_threshold):
                raise BundleValidationError("Model thresholds are out of range")
        except Exception as error:
            if settings.model_required:
                raise
            log.error("Model bundle failed to load; decisions are rule-only: %s: %s", type(error).__name__, error)
            return cls(unavailable_reason="MODEL_LOAD_FAILED", **options)
        log.info("Loaded model %s (fraud threshold %.6g, anomaly policy %s)", bundle.version,
                 policy.fraud_review_threshold, "enabled" if policy.anomaly_policy_enabled else "shadow")
        return cls(bundle=bundle, policy=policy, **options)

    def _fallback(self, status, reason, as_of=None):
        provenance = {}
        if self.bundle is not None:
            provenance = {
                "model_version": self.bundle.version,
                "feature_schema_version": FEATURE_SCHEMA_VERSION,
                "fraud_review_threshold": self.policy.fraud_review_threshold,
            }
        return ScoringOutcome(ModelAssessment(status=status, feature_as_of=as_of, fallback_reason=reason,
                                              anomaly_policy_enabled=self.anomaly_policy_enabled, **provenance))

    def assess(self, connection, merchant_id: str, transaction: TransactionInput) -> ScoringOutcome:
        if self.bundle is None:
            return self._fallback("unavailable", self.unavailable_reason)
        if transaction.currency not in SUPPORTED_CURRENCIES:
            return self._fallback("invalid_features", "CURRENCY_NOT_IN_FEATURE_CONTRACT")
        # The __other__ indicator had no training rows, so a score for an unseen category
        # would be extrapolation rather than a measured model output.
        if transaction.merchant_category not in self.bundle.preprocessor.categories[:-1]:
            return self._fallback("invalid_features", "CATEGORY_NOT_IN_TRAINING_VOCABULARY")
        occurred_at = transaction.occurred_at
        as_of = connection.execute("SELECT statement_timestamp() AS as_of").fetchone()["as_of"]
        if (occurred_at - as_of).total_seconds() > self.max_lag_seconds:
            # Events between feature_as_of and occurred_at are unknown to the snapshot.
            return self._fallback("stale_features", "FEATURE_SNAPSHOT_BEHIND_EVENT", as_of)
        event_second = datetime.fromtimestamp(math.floor(occurred_at.timestamp()), UTC)
        rows = connection.execute(
            "SELECT occurred_at, request->'amount_minor' AS amount_minor, "
            "request->>'merchant_category' AS merchant_category FROM transactions "
            "WHERE merchant_id=%s AND account_id=%s AND occurred_at >= %s AND occurred_at < %s "
            "ORDER BY occurred_at DESC LIMIT %s",
            (merchant_id, transaction.account_id, event_second - timedelta(seconds=HISTORY_SECONDS),
             event_second, self.history_max_rows + 1),
        ).fetchall()
        if len(rows) > self.history_max_rows:
            return self._fallback("invalid_features", "HISTORY_LIMIT_EXCEEDED", as_of)
        history = []
        for row in rows:
            amount, category = row["amount_minor"], row["merchant_category"]
            if type(amount) is not int or amount <= 0 or not isinstance(category, str) or not category:
                return self._fallback("invalid_features", "HISTORY_ROW_INVALID", as_of)
            history.append(PriorTransaction(row["occurred_at"], amount, category))
        features = compute_features(transaction.amount_minor, transaction.merchant_category, occurred_at, history)
        if not all(math.isfinite(value) for value in features.values()):
            return self._fallback("invalid_features", "NON_FINITE_FEATURE", as_of)
        matrix = np.array([encode(features, transaction.merchant_category, self.bundle.preprocessor.categories)])
        try:
            probability = float(self.bundle.fraud_probability(matrix)[0])
        except Exception:
            log.exception("XGBoost scoring failed")
            return self._fallback("unavailable", "MODEL_SCORING_ERROR", as_of)
        if not (math.isfinite(probability) and 0 <= probability <= 1):
            return self._fallback("unavailable", "MODEL_SCORING_ERROR", as_of)
        try:
            anomaly = float(self.bundle.anomaly_score(matrix)[0])
            anomaly = anomaly if math.isfinite(anomaly) else None
        except Exception:
            log.exception("Isolation Forest scoring failed; recording no anomaly score")
            anomaly = None
        assessment = ModelAssessment(
            status="scored",
            model_version=self.bundle.version,
            feature_schema_version=FEATURE_SCHEMA_VERSION,
            feature_as_of=as_of,
            fraud_probability=probability,
            fraud_review_threshold=self.policy.fraud_review_threshold,
            anomaly_score=anomaly,
            anomaly_policy_enabled=self.anomaly_policy_enabled,
        )
        return ScoringOutcome(assessment, features)
