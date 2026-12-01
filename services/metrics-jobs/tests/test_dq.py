"""Unit tests for dq-run: which checks run, and how an error is recorded."""

from pathlib import Path

import pytest

from btp_metrics_jobs import dq
from btp_metrics_jobs.settings import MetricsJobsSettings


def test_check_files_sorted_by_name(tmp_path: Path) -> None:
    """Each .sql file in checks/ is one check; other files are ignored."""
    checks = tmp_path / "checks"
    checks.mkdir()
    for name in ["volume.sql", "coverage.sql", "README.md"]:
        (checks / name).write_text("SELECT 1;")
    assert [p.stem for p in dq.check_files(tmp_path)] == ["coverage", "volume"]


def test_check_files_empty_is_an_error(tmp_path: Path) -> None:
    """A wrong BTP_METRICS_SQL_DIR fails loudly instead of checking nothing."""
    with pytest.raises(FileNotFoundError):
        dq.check_files(tmp_path)


def test_repo_has_the_five_checks() -> None:
    """The checks ADR-0010 describes, one file each."""
    assert [p.stem for p in dq.check_files(MetricsJobsSettings().metrics_sql_dir)] == [
        "coverage",
        "delay_plausibility",
        "freshness",
        "match_rate",
        "volume",
    ]


def test_error_result_is_a_fail_with_the_message() -> None:
    """A check that can't run is a failure of the whole check, with the reason kept."""
    r = dq.error_result("coverage", RuntimeError("relation does not exist\n"))
    assert (r.check_name, r.scope, r.status, r.value) == ("coverage", "all", "fail", None)
    assert r.details == {"error": "relation does not exist"}
