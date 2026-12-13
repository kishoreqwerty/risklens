from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")
    database_url: str
    merchant_api_keys: dict[str, str]
    # Development-only merchants (e.g. dataset replay), kept in the optional, git-ignored
    # .env.replay file so .env is never rewritten. Merged into merchant_api_keys.
    dev_merchant_api_keys: dict[str, str] = {}
    rules_path: Path = Path("config/rules.json")
    db_connect_timeout: int = Field(default=5, ge=1, le=60)
    db_statement_timeout_ms: int = Field(default=5000, ge=100, le=60000)
    # API connection pool, per API process (total connections = processes x maximum, plus the
    # other services' own connections). A request waits up to the checkout timeout for a free
    # connection, then gets 503.
    db_pool_max_size: int = Field(default=5, ge=1, le=100)
    db_pool_timeout_seconds: float = Field(default=2.0, gt=0, le=60)
    # HTTP limits (Phase 7). Bodies larger than this get 413 before any processing (all routes).
    max_request_body_bytes: int = Field(default=65536, ge=1024, le=10 * 1024 * 1024)
    # Per authenticated merchant, across every API process: at most this many requests per fixed window
    # on the merchant-authenticated /v1 routes, then 429 with Retry-After. 0 disables the limit.
    rate_limit_requests: int = Field(default=1200, ge=0, le=1_000_000)
    rate_limit_window_seconds: int = Field(default=60, ge=1, le=3600)
    # Investigation and question job backpressure (Phase 7). A new job is refused (503 QUEUE_FULL with
    # Retry-After) while the merchant has this many unfinished (queued or running) jobs, or the shared queue
    # has the total. Existing jobs are still returned for repeated requests.
    investigation_queue_max_per_merchant: int = Field(default=20, ge=1, le=10_000)
    investigation_queue_max_total: int = Field(default=100, ge=1, le=100_000)
    investigation_queue_retry_after_seconds: int = Field(default=30, ge=1, le=3600)
    # Model scoring. No bundle path means rule-only decisions (status "unavailable").
    model_bundle_path: Path | None = None
    # true: refuse to start if the configured bundle fails validation.
    # false: start, log the error, and record MODEL_LOAD_FAILED on each decision.
    model_required: bool = False
    # Optional candidate bundle scored in shadow (Phase 7): same decision-time features as the serving model,
    # recorded separately (transactions.candidate_assessment), never used for the decision. Unset = disabled.
    # A candidate that fails to load or score never affects serving (even with MODEL_REQUIRED=true).
    model_candidate_bundle_path: Path | None = None
    # Unset thresholds use the validation-selected values in the bundle manifest.
    model_fraud_review_threshold: float | None = Field(default=None, gt=0, lt=1)
    model_anomaly_review_threshold: float | None = None
    # Shadow mode by default: anomaly scores are recorded but never change decisions.
    model_anomaly_policy_enabled: bool = False
    # Score only when the event is at most this far ahead of the feature snapshot.
    model_feature_max_lag_seconds: int = Field(default=60, ge=0, le=3600)
    # Fall back (invalid_features) rather than truncate when history is larger than this.
    model_history_max_rows: int = Field(default=2000, ge=1, le=100000)
    # Feature history source for scoring (Phase 3). postgres is the default and the
    # fallback-free Phase 2 path. redis uses the streaming feature store, with an explicit
    # stale/missing fallback to rule-only decisions.
    feature_source: Literal["postgres", "redis"] = "postgres"
    # Optional shadow source: computed and recorded in events, never used for decisions.
    feature_shadow_source: Literal["", "redis"] = ""
    redis_url: str = "redis://redis:6379/0"
    redis_timeout_ms: int = Field(default=100, ge=10, le=5000)
    feature_store_prefix: str = Field(default="rl:feat", pattern=r"^[A-Za-z0-9_.:-]+$")
    feature_late_margin_seconds: int = Field(default=7 * 86400, ge=0, le=90 * 86400)
    feature_watermark_grace_seconds: float = Field(default=1.0, ge=0, le=60)
    kafka_topic_partitions: int = Field(default=6, ge=1, le=256)

    # Analyst sign-in (Phase 7): OpenID Connect authorization code flow with PKCE; the API is the
    # confidential client and keeps server-side sessions. Unset issuer = analyst sign-in disabled
    # (merchant API keys still work for service ingestion).
    oidc_issuer: str | None = None  # as browsers and ID tokens see it, e.g. https://login.example.com
    # Optional base URL the API uses for back-channel calls (discovery, token, keys) when the issuer
    # host is not reachable from the API container (local Compose: http://dex:5556/dex).
    oidc_internal_url: str | None = None
    oidc_client_id: str | None = None
    oidc_client_secret: SecretStr | None = None
    oidc_redirect_uri: str | None = None  # e.g. http://127.0.0.1:5173/api/auth/callback
    oidc_scopes: str = "openid email profile"
    session_idle_minutes: int = Field(default=30, ge=1, le=24 * 60)
    session_absolute_hours: int = Field(default=8, ge=1, le=7 * 24)
    session_cookie_name: str = Field(default="risklens_session", pattern=r"^[A-Za-z0-9_-]+$")
    # Must be true whenever the dashboard is served over HTTPS (any deployment).
    session_cookie_secure: bool = False

    @field_validator("model_bundle_path", "model_candidate_bundle_path", "model_fraud_review_threshold", "model_anomaly_review_threshold",
                     "oidc_issuer", "oidc_internal_url", "oidc_client_id", "oidc_client_secret", "oidc_redirect_uri",
                     mode="before")
    @classmethod
    def blank_is_unset(cls, value):
        return None if isinstance(value, str) and not value.strip() else value

    @field_validator("merchant_api_keys")
    @classmethod
    def valid_keys(cls, value):
        return check_keys(value)

    @model_validator(mode="after")
    def merge_dev_merchants(self):
        if self.dev_merchant_api_keys:
            if set(self.dev_merchant_api_keys) & set(self.merchant_api_keys):
                raise ValueError("Development merchant names must not reuse configured merchant names")
            self.merchant_api_keys = check_keys({**self.merchant_api_keys, **self.dev_merchant_api_keys})
        return self


def check_keys(value: dict[str, str]) -> dict[str, str]:
    if not value or any(not merchant or len(key) < 24 for merchant, key in value.items()):
        raise ValueError("Each merchant needs a key of at least 24 characters")
    if len(set(value.values())) != len(value):
        raise ValueError("Merchant API keys must be unique")
    return value
