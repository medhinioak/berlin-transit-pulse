"""Settings for the stop-event processor, read from BTP_* environment variables."""

from datetime import datetime
from typing import Literal

from pydantic import AwareDatetime, Field, field_validator

from btp_common.config import BaseServiceSettings
from btp_common.fixtures import fixture_as_of


class ProcessorSettings(BaseServiceSettings):
    """Kafka, database, batching and finalisation settings; defaults match the compose stack."""

    service_name: str = "processor"
    # 127.0.0.1:9094 is the compose broker's host listener (IPv4 only); compose sets kafka:9092.
    kafka_bootstrap: str = "127.0.0.1:9094"
    kafka_topic: str = "trip-updates"
    kafka_group: str = "btp-processor"
    pg_host: str = "localhost"
    pg_port: int = 5432
    pg_db: str = "btp"
    pg_user: str = "btp_processor"
    pg_processor_password: str = "dev_processor"
    # A batch is written in one transaction and its offsets committed after it.
    batch_max_messages: int = Field(default=500, ge=1)
    batch_max_wait_s: float = Field(default=1.0, gt=0)
    # Finalisation (ADR-0004): a stop is final this long after its predicted time, and its
    # prediction counts as fresh if made at most this long before that time.
    finalise_grace_s: int = Field(default=600, ge=60)
    fresh_prediction_s: int = Field(default=120, ge=0)
    # Reference time for finalisation and housekeeping (ADR-0019), as for metrics-api. Unset
    # in live mode: the database's now(). In fixtures mode, the recording time of the set.
    as_of: AwareDatetime | None = None
    feed_mode: Literal["live", "fixtures"] = "live"
    fixture_set: str = "rush-hour"

    @field_validator("as_of", mode="before")
    @classmethod
    def _empty_is_unset(cls, value: object) -> object:
        """Treat BTP_AS_OF= (compose passes it through empty) as not set."""
        return None if isinstance(value, str) and not value.strip() else value


def reference_time(settings: ProcessorSettings) -> datetime | None:
    """Return the time to pin btp.as_of to, or None to use the database's now()."""
    if settings.as_of is not None:
        return settings.as_of
    if settings.feed_mode == "fixtures":
        return fixture_as_of(settings.fixture_set)
    return None
