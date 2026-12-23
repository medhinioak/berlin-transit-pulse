"""Settings for metrics-jobs, read from BTP_* environment variables."""

from datetime import datetime
from pathlib import Path
from typing import Literal

from pydantic import AwareDatetime, Field, field_validator

from btp_common.config import BaseServiceSettings
from btp_common.fixtures import fixture_as_of

# Editable install (host, tests): src/btp_metrics_jobs/settings.py -> services/metrics-jobs/sql.
# The image has no source tree, so its Dockerfile copies sql/ and sets BTP_METRICS_SQL_DIR.
_SOURCE_SQL_DIR = Path(__file__).resolve().parents[2] / "sql"


class MetricsJobsSettings(BaseServiceSettings):
    """Database settings, the SQL folder and the reference time; defaults match compose."""

    service_name: str = "metrics-jobs"
    pg_host: str = "localhost"
    pg_port: int = 5432
    pg_db: str = "btp"
    pg_user: str = "btp_metrics_jobs"
    pg_metrics_jobs_password: str = "dev_metrics_jobs"
    metrics_sql_dir: Path = _SOURCE_SQL_DIR
    # The views read events.*, which the processor creates when it starts. In compose both
    # start together, so apply-sql waits for those tables this long before giving up.
    wait_for_tables_s: float = Field(default=60.0, ge=0)
    # Reference time of dq-run (ADR-0019), as for the processor and metrics-api. Unset in
    # live mode: the database's now(). In fixtures mode, the recording time of the set.
    as_of: AwareDatetime | None = None
    feed_mode: Literal["live", "fixtures"] = "live"
    fixture_set: str = "rush-hour"

    @field_validator("as_of", mode="before")
    @classmethod
    def _empty_is_unset(cls, value: object) -> object:
        """Treat BTP_AS_OF= (compose passes it through empty) as not set."""
        return None if isinstance(value, str) and not value.strip() else value


def reference_time(settings: MetricsJobsSettings) -> datetime | None:
    """Return the time to pin btp.as_of to, or None to use the database's now()."""
    if settings.as_of is not None:
        return settings.as_of
    if settings.feed_mode == "fixtures":
        return fixture_as_of(settings.fixture_set)
    return None
