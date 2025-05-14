"""SQLite persistence and atomic job queue operations."""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any

from .config import Config


VALID_STATUSES = frozenset({"PENDING", "RUNNING", "DONE", "FAILED", "DLQ"})


def now_ms() -> int:
    return time.time_ns() // 1_000_000


class QueueLimitError(Exception):
    """Raised when a user's queue quota or rate limit is exceeded."""


class JobStore:
    def __init__(self, database_path: str | Path, config: Config | None = None) -> None:
        self.path = Path(database_path).resolve()
        self.config = config or Config(database_path=self.path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.initialize()

    def connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=5, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 5000")
        return connection

    def initialize(self) -> None:
        schema = Path(__file__).with_name("schema.sql").read_text(encoding="utf-8")
        connection = self.connect()
        try:
            connection.executescript(schema)
        finally:
            connection.close()

    def submit_job(
        self,
        user_id: str,
        payload: Any,
        idempotency_key: str | None = None,
    ) -> tuple[dict[str, Any], bool]:
        """Insert a job or return the existing idempotent submission.

        Returns (response, created), where created controls the HTTP 201/200 status.
        The immediate transaction makes quota checks and insertion one atomic action.
        """
        timestamp = now_ms()
        connection = self.connect()
        try:
            connection.execute("BEGIN IMMEDIATE")

            if idempotency_key:
                existing = connection.execute(
                    """
                    SELECT id, status FROM jobs
                    WHERE user_id = ? AND idempotency_key = ?
                    """,
                    (user_id, idempotency_key),
                ).fetchone()
                if existing:
                    connection.commit()
                    return {
                        "job_id": existing["id"],
                        "status": existing["status"],
                        "idempotent": True,
                    }, False

            running_count = connection.execute(
                "SELECT COUNT(*) FROM jobs WHERE user_id = ? AND status = 'RUNNING'",
                (user_id,),
            ).fetchone()[0]
            if running_count >= self.config.max_running_jobs:
                raise QueueLimitError("Max concurrent running jobs exceeded")

            recent_count = connection.execute(
                "SELECT COUNT(*) FROM jobs WHERE user_id = ? AND created_at >= ?",
                (user_id, timestamp - 60_000),
            ).fetchone()[0]
            if recent_count >= self.config.max_submissions_per_minute:
                raise QueueLimitError("Job submission rate limit exceeded")

            job_id = str(uuid.uuid4())
            connection.execute(
                """
                INSERT INTO jobs (
                    id, user_id, payload, status, retry_count, max_retries,
                    leased_until, worker_id, idempotency_key, created_at, updated_at
                ) VALUES (?, ?, ?, 'PENDING', 0, ?, NULL, NULL, ?, ?, ?)
                """,
                (
                    job_id,
                    user_id,
                    json.dumps(payload, separators=(",", ":"), allow_nan=False),
                    self.config.max_retries,
                    idempotency_key,
                    timestamp,
                    timestamp,
                ),
            )
            connection.commit()
            return {"job_id": job_id, "status": "PENDING"}, True
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def list_jobs(
        self,
        user_id: str,
        status: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        query = """
            SELECT id, status, retry_count, worker_id, created_at, updated_at
            FROM jobs WHERE user_id = ?
        """
        parameters: list[Any] = [user_id]
        if status:
            query += " AND status = ?"
            parameters.append(status)
        query += " ORDER BY created_at DESC LIMIT ?"
        parameters.append(min(max(limit, 1), 100))
        connection = self.connect()
        try:
            rows = connection.execute(query, parameters).fetchall()
        finally:
            connection.close()
        return [dict(row) for row in rows]

    def get_job(self, user_id: str, job_id: str) -> dict[str, Any] | None:
        connection = self.connect()
        try:
            row = connection.execute(
                """
                SELECT id, user_id, payload, status, retry_count, max_retries,
                       leased_until, worker_id, idempotency_key, created_at, updated_at
                FROM jobs WHERE id = ? AND user_id = ?
                """,
                (job_id, user_id),
            ).fetchone()
        finally:
            connection.close()
        if row is None:
            return None
        job = dict(row)
        job["payload"] = json.loads(job["payload"])
        job.pop("user_id")
        return job

    def metrics(self, user_id: str) -> dict[str, int]:
        counts = {status: 0 for status in VALID_STATUSES}
        connection = self.connect()
        try:
            rows = connection.execute(
                """
                SELECT status, COUNT(*) AS count
                FROM jobs WHERE user_id = ? GROUP BY status
                """,
                (user_id,),
            ).fetchall()
            retries = connection.execute(
                "SELECT COALESCE(SUM(retry_count), 0) FROM jobs WHERE user_id = ?",
                (user_id,),
            ).fetchone()[0]
        finally:
            connection.close()
        for row in rows:
            counts[row["status"]] = row["count"]
        return {
            "total_jobs": sum(counts.values()),
            "pending_jobs": counts["PENDING"],
            "running_jobs": counts["RUNNING"],
            "done_jobs": counts["DONE"],
            "failed_jobs": counts["FAILED"],
            "dlq_jobs": counts["DLQ"],
            "total_retries": retries,
            "generated_at": now_ms(),
        }

    def lease_next(self, worker_id: str, lease_ms: int) -> dict[str, Any] | None:
        timestamp = now_ms()
        connection = self.connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            candidate = connection.execute(
                """
                SELECT * FROM jobs
                WHERE status IN ('PENDING', 'FAILED')
                   OR (status = 'RUNNING' AND leased_until < ?)
                ORDER BY created_at
                LIMIT 1
                """,
                (timestamp,),
            ).fetchone()
            if candidate is None:
                connection.commit()
                return None
            leased_until = timestamp + lease_ms
            connection.execute(
                """
                UPDATE jobs
                SET status = 'RUNNING', leased_until = ?, worker_id = ?, updated_at = ?
                WHERE id = ?
                """,
                (leased_until, worker_id, timestamp, candidate["id"]),
            )
            connection.commit()
            job = dict(candidate)
            job.update(
                status="RUNNING",
                leased_until=leased_until,
                worker_id=worker_id,
                updated_at=timestamp,
            )
            job["payload"] = json.loads(job["payload"])
            return job
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def mark_done(self, job_id: str, worker_id: str) -> bool:
        connection = self.connect()
        try:
            result = connection.execute(
                """
                UPDATE jobs
                SET status = 'DONE', leased_until = NULL, updated_at = ?
                WHERE id = ? AND status = 'RUNNING' AND worker_id = ?
                """,
                (now_ms(), job_id, worker_id),
            )
        finally:
            connection.close()
        return result.rowcount == 1

    def mark_failed(self, job_id: str, worker_id: str) -> tuple[str, int] | None:
        connection = self.connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            job = connection.execute(
                """
                SELECT retry_count, max_retries FROM jobs
                WHERE id = ? AND status = 'RUNNING' AND worker_id = ?
                """,
                (job_id, worker_id),
            ).fetchone()
            if job is None:
                connection.commit()
                return None

            next_retry = job["retry_count"] + 1
            if next_retry > job["max_retries"]:
                status = "DLQ"
                retry_count = job["retry_count"]
            else:
                status = "FAILED"
                retry_count = next_retry

            connection.execute(
                """
                UPDATE jobs
                SET status = ?, retry_count = ?, leased_until = NULL, updated_at = ?
                WHERE id = ? AND worker_id = ?
                """,
                (status, retry_count, now_ms(), job_id, worker_id),
            )
            connection.commit()
            return status, retry_count
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()
