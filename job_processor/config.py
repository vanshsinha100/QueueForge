"""Application configuration."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


@dataclass(frozen=True, slots=True)
class Config:
    host: str = field(default_factory=lambda: os.getenv("JOB_PROCESSOR_HOST", "127.0.0.1"))
    port: int = field(default_factory=lambda: int(os.getenv("JOB_PROCESSOR_PORT", "4000")))
    database_path: Path = field(
        default_factory=lambda: Path(os.getenv("JOB_PROCESSOR_DB", "queue.db")).resolve()
    )
    users: dict[str, str] = field(
        default_factory=lambda: {
            "user-1-key": "user-1",
            "user-2-key": "user-2",
        }
    )
    max_running_jobs: int = 5
    max_submissions_per_minute: int = 10
    max_retries: int = 3
    lease_ms: int = 30_000
    poll_interval_ms: int = 2_000

