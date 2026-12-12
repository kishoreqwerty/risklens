from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class StreamingSettings(BaseSettings):
    """Configuration for the publisher and consumers (environment or .env)."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")
    database_url: str
    db_connect_timeout: int = Field(default=5, ge=1, le=60)
    db_statement_timeout_ms: int = Field(default=5000, ge=100, le=60000)
    kafka_bootstrap_servers: str = "kafka:9092"
    kafka_topic: str = "risklens.transaction-decided"
    # Analyst disposition feedback (Phase 5); kept off the decision topic its consumers read.
    kafka_feedback_topic: str = "risklens.case-feedback"
    kafka_topic_partitions: int = Field(default=6, ge=1, le=256)
    kafka_delivery_timeout_ms: int = Field(default=30000, ge=1000, le=300000)
    publisher_batch_size: int = Field(default=200, ge=1, le=5000)
    publisher_idle_seconds: float = Field(default=0.2, gt=0, le=60)
    publisher_max_backoff_seconds: float = Field(default=30, gt=0, le=600)
    case_consumer_group: str = "risklens-cases"
    feature_consumer_group: str = "risklens-features"
    redis_url: str = "redis://redis:6379/0"
    feature_store_prefix: str = Field(default="rl:feat", pattern=r"^[A-Za-z0-9_.:-]+$")
    feature_late_margin_seconds: int = Field(default=7 * 86400, ge=0, le=90 * 86400)
    consumer_poll_seconds: float = Field(default=0.5, gt=0, le=10)
    # A consumer whose group coordinator stays unreachable this long is recreated (Phase 7; see
    # streaming/consumer.py). Must exceed a normal rebalance; the session timeout is 45 s.
    consumer_coordinator_timeout_seconds: float = Field(default=90, ge=10, le=3600)
