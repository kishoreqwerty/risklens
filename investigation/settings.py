from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class InvestigationSettings(BaseSettings):
    """Agent, provider, retrieval and worker configuration (environment or .env).

    Live OpenAI calls require INVESTIGATION_PROVIDER=openai, OPENAI_LIVE_ENABLED=true,
    an OPENAI_API_KEY, an OPENAI_MODEL and a positive INVESTIGATION_LIVE_TOKEN_BUDGET.
    """

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")
    database_url: str
    db_connect_timeout: int = Field(default=5, ge=1, le=60)
    db_statement_timeout_ms: int = Field(default=5000, ge=100, le=60000)

    investigation_provider: Literal["disabled", "fake", "openai"] = "disabled"
    openai_api_key: SecretStr | None = None
    openai_model: str | None = None
    openai_base_url: str | None = None
    openai_live_enabled: bool = False
    # Total input + output tokens all live calls may use (checked before every call). Cumulative over
    # the ledger's whole history, including any historical carry-over (investigation/budget.py).
    investigation_live_token_budget: int = Field(default=0, ge=0)
    # Separate database for paid-call accounting (e.g. dbname=risklens_ledger). Required for live
    # providers; never the job database, never touched by test fixtures.
    live_ledger_database_url: str | None = None
    live_ledger_id: str = Field(default="openai-live", min_length=1, max_length=100)
    # Optional prices (USD per 1M tokens) for cost estimates; leave unset if unknown.
    openai_input_usd_per_mtok: float | None = Field(default=None, ge=0)
    openai_output_usd_per_mtok: float | None = Field(default=None, ge=0)

    investigation_max_rounds: int = Field(default=8, ge=1, le=30)
    investigation_question_max_rounds: int = Field(default=5, ge=1, le=30)
    investigation_max_tool_calls: int = Field(default=12, ge=1, le=60)
    investigation_max_output_tokens_per_call: int = Field(default=1200, ge=64, le=16000)
    investigation_max_output_tokens: int = Field(default=6000, ge=64, le=100000)
    investigation_max_input_tokens: int = Field(default=80000, ge=1000, le=2000000)
    investigation_max_seconds: float = Field(default=180, gt=0, le=3600)
    investigation_max_repairs: int = Field(default=2, ge=0, le=5)
    investigation_provider_timeout_seconds: float = Field(default=30, gt=0, le=300)
    investigation_provider_max_retries: int = Field(default=2, ge=0, le=5)
    investigation_provider_backoff_seconds: float = Field(default=1.0, ge=0, le=60)
    investigation_tool_result_max_chars: int = Field(default=8000, ge=500, le=50000)

    # react (default): the model selects tools. baseline: fixed evidence, then one summary request
    # (an evaluation strategy; its jobs carry the baseline's versions and are created only by evaluation).
    investigation_strategy: Literal["react", "baseline"] = "react"
    investigation_worker_concurrency: int = Field(default=2, ge=1, le=16)
    investigation_lease_seconds: int = Field(default=120, ge=10, le=3600)
    investigation_max_attempts: int = Field(default=3, ge=1, le=10)
    investigation_poll_seconds: float = Field(default=1.0, gt=0, le=60)

    embedding_provider: Literal["hash", "openai"] = "hash"
    embedding_model: str = "feature-hash-v1"
    embedding_dimensions: int = Field(default=384, ge=8, le=4000)
    rag_corpus_dir: str = "rag/corpus"
