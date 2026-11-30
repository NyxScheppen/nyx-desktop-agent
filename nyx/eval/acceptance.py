"""Summary of the latest published end-to-end acceptance run."""

from datetime import datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Literal

from pydantic import BaseModel, NonNegativeInt

REPORT_PATH = Path("data/e2e-report.json")


class AcceptanceDriver(BaseModel):
    name: str
    status: Literal["passed", "failed", "timed_out", "interrupted", "not_run"]
    duration_ms: NonNegativeInt | None = None


class AcceptanceReport(BaseModel):
    started_at: datetime
    finished_at: datetime
    drivers: list[AcceptanceDriver]


def read_report(path: Path) -> AcceptanceReport | None:
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return None
    return AcceptanceReport.model_validate_json(data)


def write_report(path: Path, report: AcceptanceReport) -> None:
    """Publish a complete snapshot while a running host may be reading it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False) as temporary:
        staging = Path(temporary.name)
    try:
        staging.write_text(report.model_dump_json(), encoding="utf-8")
        staging.replace(path)
    finally:
        staging.unlink(missing_ok=True)
