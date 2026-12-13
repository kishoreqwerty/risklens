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

import hashlib
import json
import logging
import math
import threading
import time
from dataclasses import dataclass, field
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
    shadow: dict | None = None
    # Candidate (shadow) model result, recorded separately from the decision; None when no candidate is configured.
    candidate: dict | None = None


def features_sha256(features: dict) -> str:
    """Fingerprint of a feature snapshot, comparable with the outbox event's model_features."""
    return hashlib.sha256(json.dumps(features, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


@dataclass
class Candidate:
    """A bundle scored in shadow beside the serving model (Phase 7). Never used for decisions.

    `bundle`/`policy` are None when the configured candidate failed to load (`load_error` says why). Counters are
    per process and reported by GET /health/model so an operator can see candidate failures."""

    path: str
    bundle: object = None
    policy: PolicyConfig | None = None
    load_error: str | None = None
    counts: dict = field(default_factory=lambda: {"scored": 0, "error": 0, "invalid_features": 0, "not_scored": 0,
                                                  "unavailable": 0})
    last_error: str | None = None
    lock: threading.Lock = field(default_factory=threading.Lock)

    def count(self, status: str, error: str | None = None) -> None:
        with self.lock:
            self.counts[status] = self.counts.get(status, 0) + 1
            if error:
                self.last_error = error
        from observability import metrics as obs

        obs.CANDIDATE_SCORES.labels(status).inc()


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


@dataclass(frozen=True)
class HistoryResult:
    """Prior events for one transaction, or the reason they cannot be used."""

    source: str
    as_of: datetime | None = None
    history: list[PriorTransaction] | None = None
    status: str | None = None  # None when usable; otherwise stale_features or invalid_features
    reason: str | None = None


class PostgresHistory:
    """Phase 2 source: committed rows of the transactions table (commit-visible history)."""

    name = "postgres"

    def __init__(self, max_lag_seconds: int, max_rows: int):
        self.max_lag_seconds = max_lag_seconds
        self.max_rows = max_rows

    def fetch(self, connection, merchant_id: str, transaction: TransactionInput) -> HistoryResult:
        occurred_at = transaction.occurred_at
        as_of = connection.execute("SELECT statement_timestamp() AS as_of").fetchone()["as_of"]
        if (occurred_at - as_of).total_seconds() > self.max_lag_seconds:
            # Events between feature_as_of and occurred_at are unknown to the snapshot.
            return HistoryResult(self.name, as_of, status="stale_features", reason="FEATURE_SNAPSHOT_BEHIND_EVENT")
        event_second = datetime.fromtimestamp(math.floor(occurred_at.timestamp()), UTC)
        rows = connection.execute(
            "SELECT occurred_at, request->'amount_minor' AS amount_minor, "
            "request->>'merchant_category' AS merchant_category FROM transactions "
            "WHERE merchant_id=%s AND account_id=%s AND occurred_at >= %s AND occurred_at < %s "
            "ORDER BY occurred_at DESC LIMIT %s",
            (merchant_id, transaction.account_id, event_second - timedelta(seconds=HISTORY_SECONDS),
             event_second, self.max_rows + 1),
        ).fetchall()
        if len(rows) > self.max_rows:
            return HistoryResult(self.name, as_of, status="invalid_features", reason="HISTORY_LIMIT_EXCEEDED")
        history = []
        for row in rows:
            amount, category = row["amount_minor"], row["merchant_category"]
            if type(amount) is not int or amount <= 0 or not isinstance(category, str) or not category:
                return HistoryResult(self.name, as_of, status="invalid_features", reason="HISTORY_ROW_INVALID")
            history.append(PriorTransaction(row["occurred_at"], amount, category))
        return HistoryResult(self.name, as_of, history)


class RedisHistory:
    """Phase 3 source: prior events applied to Redis by the feature worker.

    feature_as_of is the applied watermark W: every event Kafka appended before W has been
    applied. The account is usable only if none of its committed events in the 30-day
    window is unpublished or was published at or after W - grace (checked in PostgreSQL
    inside the request transaction). Otherwise the result is stale_features, never zero
    activity.
    """

    name = "redis"

    def __init__(self, store, partitions: int, max_lag_seconds: int, max_rows: int, grace_seconds: float):
        self.store = store
        self.partitions = partitions
        self.max_lag_seconds = max_lag_seconds
        self.max_rows = max_rows
        self.grace = timedelta(seconds=grace_seconds)

    def fetch(self, connection, merchant_id: str, transaction: TransactionInput) -> HistoryResult:
        import redis

        occurred_at = transaction.occurred_at
        event_second = math.floor(occurred_at.timestamp())
        window_start = event_second - HISTORY_SECONDS
        try:
            if self.store.marker() is None:
                return HistoryResult(self.name, status="stale_features", reason="FEATURE_STORE_NOT_INITIALIZED")
            watermark = self.store.watermark(self.partitions)  # read before history: see class docstring
            if watermark is None:
                return HistoryResult(self.name, status="stale_features", reason="FEATURE_WATERMARK_MISSING")
            if (occurred_at - watermark).total_seconds() > self.max_lag_seconds:
                return HistoryResult(self.name, watermark, status="stale_features",
                                     reason="FEATURE_SNAPSHOT_BEHIND_EVENT")
            stored = self.store.history(merchant_id, transaction.account_id, occurred_at, self.max_rows)
        except redis.RedisError:
            log.warning("Redis feature store unavailable", exc_info=True)
            return HistoryResult(self.name, status="stale_features", reason="FEATURE_STORE_UNAVAILABLE")
        if stored.trimmed_before is not None and window_start < stored.trimmed_before:
            return HistoryResult(self.name, watermark, status="invalid_features", reason="OUTSIDE_FEATURE_RETENTION")
        if stored.overflow:
            return HistoryResult(self.name, watermark, status="invalid_features", reason="HISTORY_LIMIT_EXCEEDED")
        if stored.invalid:
            return HistoryResult(self.name, watermark, status="invalid_features", reason="HISTORY_ROW_INVALID")
        behind = connection.execute(
            "SELECT count(*) AS n FROM transactions t JOIN outbox_events o ON o.transaction_id = t.id "
            "WHERE t.merchant_id=%s AND t.account_id=%s AND t.occurred_at >= %s AND t.occurred_at < %s "
            "AND o.event_type = 'transaction.decided' AND (o.published_at IS NULL OR o.published_at >= %s)",
            (merchant_id, transaction.account_id, datetime.fromtimestamp(window_start, UTC),
             datetime.fromtimestamp(event_second, UTC), watermark - self.grace),
        ).fetchone()["n"]
        if behind:
            return HistoryResult(self.name, watermark, status="stale_features", reason="FEATURE_PIPELINE_BEHIND")
        return HistoryResult(self.name, watermark, stored.history)


SHADOW_STATUS = {"stale_features": "stale", "invalid_features": "invalid"}


class ModelService:
    def __init__(self, bundle=None, policy: PolicyConfig | None = None, unavailable_reason: str | None = None,
                 max_lag_seconds: int = 60, history_max_rows: int = 2000, anomaly_policy_enabled: bool = False,
                 primary=None, shadow=None, candidate: Candidate | None = None):
        self.candidate = candidate
        self.bundle = bundle
        self.policy = policy
        self.unavailable_reason = unavailable_reason
        self.max_lag_seconds = max_lag_seconds
        self.history_max_rows = history_max_rows
        self.anomaly_policy_enabled = anomaly_policy_enabled
        self.primary = primary or PostgresHistory(max_lag_seconds, history_max_rows)
        self.shadow = shadow

    @classmethod
    def from_settings(cls, settings):
        options = {
            "max_lag_seconds": settings.model_feature_max_lag_seconds,
            "history_max_rows": settings.model_history_max_rows,
            "anomaly_policy_enabled": settings.model_anomaly_policy_enabled,
        }
        options.update(history_sources(settings))
        options["candidate"] = load_candidate(settings)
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
        log.info("Loaded model %s (fraud threshold %.6g, anomaly policy %s, feature source %s, shadow %s)",
                 bundle.version, policy.fraud_review_threshold,
                 "enabled" if policy.anomaly_policy_enabled else "shadow", options["primary"].name,
                 options["shadow"].name if options["shadow"] else "none")
        return cls(bundle=bundle, policy=policy, **options)

    def describe(self) -> dict:
        """What this process serves (GET /health/model; scripts/model_promote.py). No secrets or file contents."""
        return {**self._describe_serving(), "candidate": self._describe_candidate()}

    def _describe_candidate(self) -> dict | None:
        c = self.candidate
        if c is None:
            return None
        with c.lock:
            counts, last_error = dict(c.counts), c.last_error
        if c.bundle is None:
            return {"status": "unavailable", "reason": "CANDIDATE_LOAD_FAILED", "error": c.load_error,
                    "model_version": None, "path_name": c.path.rstrip("/").rsplit("/", 1)[-1], "counts": counts}
        return {"status": "loaded", "reason": None, "model_version": c.bundle.version,
                "identity_sha256": c.bundle.manifest.get("identity_sha256"),
                "fraud_review_threshold": c.policy.fraud_review_threshold,
                "bundle_directory": c.bundle.directory.name, "counts": counts, "last_error": last_error,
                "requires": "a loaded serving model (it scores the serving model's feature snapshot)"}

    def _describe_serving(self) -> dict:
        if self.bundle is None:
            return {"status": "unavailable", "reason": self.unavailable_reason, "model_version": None,
                    "anomaly_policy": "enabled" if self.anomaly_policy_enabled else "shadow",
                    "feature_source": self.primary.name}
        manifest = self.bundle.manifest
        return {"status": "loaded", "reason": None, "model_version": self.bundle.version,
                "identity_sha256": manifest.get("identity_sha256"),
                "feature_schema_version": manifest.get("feature_schema_version"),
                "fraud_review_threshold": self.policy.fraud_review_threshold,
                "anomaly_review_threshold": self.policy.anomaly_review_threshold,
                "anomaly_policy": "enabled" if self.policy.anomaly_policy_enabled else "shadow",
                "feature_source": self.primary.name, "bundle_directory": self.bundle.directory.name}

    def _not_scored(self, reason: str) -> dict | None:
        """Candidate record when the serving model produced no feature snapshot (rule-only fallback)."""
        c = self.candidate
        if c is None:
            return None
        status = "unavailable" if c.bundle is None else "not_scored"
        c.count(status)
        return {"status": status, "reason": "CANDIDATE_LOAD_FAILED" if c.bundle is None else reason,
                "model_version": c.bundle.version if c.bundle is not None else None, "fraud_probability": None,
                "anomaly_score": None}

    def _score_candidate(self, features: dict, category: str, as_of, source: str) -> dict | None:
        """Score the candidate on the serving model's feature snapshot. Never raises; failures are recorded."""
        c = self.candidate
        if c is None:
            return None
        if c.bundle is None:
            c.count("unavailable")
            return {"status": "unavailable", "reason": "CANDIDATE_LOAD_FAILED", "model_version": None,
                    "fraud_probability": None, "anomaly_score": None}
        started = time.perf_counter()
        record = {"model_version": c.bundle.version, "feature_schema_version": FEATURE_SCHEMA_VERSION,
                  "feature_as_of": as_of.isoformat() if as_of else None, "feature_source": source,
                  "features_sha256": None, "fraud_probability": None, "anomaly_score": None,
                  "fraud_review_threshold": c.policy.fraud_review_threshold, "reason": None}
        try:
            record["features_sha256"] = features_sha256(features)
            categories = c.bundle.preprocessor.categories
            if category not in categories[:-1]:
                record.update(status="invalid_features", reason="CATEGORY_NOT_IN_CANDIDATE_VOCABULARY")
            else:
                matrix = np.array([encode(features, category, categories)])
                probability = float(c.bundle.fraud_probability(matrix)[0])
                if not (math.isfinite(probability) and 0 <= probability <= 1):
                    raise ValueError(f"candidate probability out of range: {probability}")
                anomaly = float(c.bundle.anomaly_score(matrix)[0])
                record.update(status="scored", fraud_probability=probability,
                              anomaly_score=anomaly if math.isfinite(anomaly) else None)
        except Exception as error:  # noqa: BLE001 - a candidate must never affect the serving decision
            message = f"{type(error).__name__}: {error}"[:300]
            log.warning("Candidate model %s failed to score: %s", c.bundle.version, message)
            record.update(status="error", reason="CANDIDATE_SCORING_ERROR", error=message,
                          fraud_probability=None, anomaly_score=None)
        record["latency_ms"] = round((time.perf_counter() - started) * 1000, 3)
        c.count(record["status"], record.get("error"))
        return record

    def _fallback(self, status, reason, as_of=None, source=None, shadow=None, candidate=None):
        provenance = {}
        if self.bundle is not None:
            provenance = {
                "model_version": self.bundle.version,
                "feature_schema_version": FEATURE_SCHEMA_VERSION,
                "fraud_review_threshold": self.policy.fraud_review_threshold,
            }
        assessment = ModelAssessment(status=status, feature_as_of=as_of, fallback_reason=reason, feature_source=source,
                                     anomaly_policy_enabled=self.anomaly_policy_enabled, **provenance)
        return ScoringOutcome(assessment, shadow=shadow,
                              candidate=candidate if candidate is not None else self._not_scored(reason))

    def _shadow(self, connection, merchant_id, transaction) -> dict | None:
        """Shadow feature source: recorded in the event only, never used for the decision."""
        if self.shadow is None:
            return None
        try:
            # A savepoint keeps a failing shadow query from aborting the request transaction.
            with connection.transaction():
                result = self.shadow.fetch(connection, merchant_id, transaction)
        except Exception as error:  # noqa: BLE001 - a shadow source must never affect the decision
            log.warning("Shadow feature source failed: %s", type(error).__name__)
            return {"source": self.shadow.name, "status": "unavailable", "fallback_reason": "SHADOW_SOURCE_ERROR",
                    "feature_as_of": None, "values": None}
        values = None
        if result.status is None:
            values = compute_features(transaction.amount_minor, transaction.merchant_category,
                                      transaction.occurred_at, result.history)
        return {
            "source": result.source,
            "status": SHADOW_STATUS.get(result.status, "fresh"),
            "fallback_reason": result.reason,
            "feature_as_of": result.as_of.isoformat() if result.as_of else None,
            "values": values,
        }

    def assess(self, connection, merchant_id: str, transaction: TransactionInput) -> ScoringOutcome:
        if self.bundle is None:
            return self._fallback("unavailable", self.unavailable_reason)
        if transaction.currency not in SUPPORTED_CURRENCIES:
            return self._fallback("invalid_features", "CURRENCY_NOT_IN_FEATURE_CONTRACT")
        # The __other__ indicator had no training rows, so a score for an unseen category
        # would be extrapolation rather than a measured model output.
        if transaction.merchant_category not in self.bundle.preprocessor.categories[:-1]:
            return self._fallback("invalid_features", "CATEGORY_NOT_IN_TRAINING_VOCABULARY")
        result = self.primary.fetch(connection, merchant_id, transaction)
        shadow = self._shadow(connection, merchant_id, transaction)
        if result.status is not None:
            return self._fallback(result.status, result.reason, result.as_of, result.source, shadow)
        as_of = result.as_of
        occurred_at = transaction.occurred_at
        features = compute_features(transaction.amount_minor, transaction.merchant_category, occurred_at,
                                    result.history)
        if not all(math.isfinite(value) for value in features.values()):
            return self._fallback("invalid_features", "NON_FINITE_FEATURE", as_of, result.source, shadow)
        # Same snapshot (features, feature_as_of) for the candidate; its result never reaches the policy.
        candidate = self._score_candidate(features, transaction.merchant_category, as_of, result.source)
        matrix = np.array([encode(features, transaction.merchant_category, self.bundle.preprocessor.categories)])
        try:
            probability = float(self.bundle.fraud_probability(matrix)[0])
        except Exception:
            log.exception("XGBoost scoring failed")
            return self._fallback("unavailable", "MODEL_SCORING_ERROR", as_of, result.source, shadow, candidate)
        if not (math.isfinite(probability) and 0 <= probability <= 1):
            return self._fallback("unavailable", "MODEL_SCORING_ERROR", as_of, result.source, shadow, candidate)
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
            feature_source=result.source,
            fraud_probability=probability,
            fraud_review_threshold=self.policy.fraud_review_threshold,
            anomaly_score=anomaly,
            anomaly_policy_enabled=self.anomaly_policy_enabled,
        )
        return ScoringOutcome(assessment, features, shadow, candidate)


def load_candidate(settings) -> Candidate | None:
    """Load the optional candidate bundle with the serving checks; a failure is recorded, never raised."""
    path = settings.model_candidate_bundle_path
    if path is None:
        return None
    try:
        bundle = load_serving_bundle(path)
        policy = PolicyConfig(fraud_review_threshold=manifest_threshold(bundle.manifest, "fraud_review"),
                              anomaly_review_threshold=manifest_threshold(bundle.manifest, "anomaly_review"),
                              anomaly_policy_enabled=settings.model_anomaly_policy_enabled)
        if not 0 < policy.fraud_review_threshold < 1:
            raise BundleValidationError("Candidate fraud threshold is out of range")
    except Exception as error:  # noqa: BLE001 - a broken candidate never affects serving
        message = f"{type(error).__name__}: {error}"[:300]
        log.error("Candidate model bundle failed to load; shadow scoring is off: %s", message)
        return Candidate(path=str(path), load_error=message)
    log.info("Loaded candidate model %s in shadow (fraud threshold %.6g); it never affects decisions",
             bundle.version, policy.fraud_review_threshold)
    return Candidate(path=str(path), bundle=bundle, policy=policy)


def history_sources(settings) -> dict:
    """Build the primary and optional shadow history sources once per process."""
    postgres = PostgresHistory(settings.model_feature_max_lag_seconds, settings.model_history_max_rows)
    redis_source = None
    if "redis" in (settings.feature_source, settings.feature_shadow_source):
        import redis

        from app.feature_store import RedisFeatureStore

        timeout = settings.redis_timeout_ms / 1000
        client = redis.Redis.from_url(settings.redis_url, socket_timeout=timeout, socket_connect_timeout=timeout)
        store = RedisFeatureStore(client, settings.feature_store_prefix, settings.feature_late_margin_seconds)
        redis_source = RedisHistory(store, settings.kafka_topic_partitions, settings.model_feature_max_lag_seconds,
                                    settings.model_history_max_rows, settings.feature_watermark_grace_seconds)
    primary = redis_source if settings.feature_source == "redis" else postgres
    shadow = redis_source if settings.feature_shadow_source == "redis" else None
    return {"primary": primary, "shadow": shadow}
