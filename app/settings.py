from pathlib import Path

from pydantic import Field, field_validator, model_validator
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
    # Model scoring. No bundle path means rule-only decisions (status "unavailable").
    model_bundle_path: Path | None = None
    # true: refuse to start if the configured bundle fails validation.
    # false: start, log the error, and record MODEL_LOAD_FAILED on each decision.
    model_required: bool = False
    # Unset thresholds use the validation-selected values in the bundle manifest.
    model_fraud_review_threshold: float | None = Field(default=None, gt=0, lt=1)
    model_anomaly_review_threshold: float | None = None
    # Shadow mode by default: anomaly scores are recorded but never change decisions.
    model_anomaly_policy_enabled: bool = False
    # Score only when the event is at most this far ahead of the feature snapshot.
    model_feature_max_lag_seconds: int = Field(default=60, ge=0, le=3600)
    # Fall back (invalid_features) rather than truncate when history is larger than this.
    model_history_max_rows: int = Field(default=2000, ge=1, le=100000)

    @field_validator("model_bundle_path", "model_fraud_review_threshold", "model_anomaly_review_threshold",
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
