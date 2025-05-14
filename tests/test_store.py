from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from job_processor.config import Config
from job_processor.database import JobStore, QueueLimitError


class StoreLimitTests(unittest.TestCase):
    def test_submission_rate_limit_is_per_user(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            config = Config(
                database_path=Path(folder) / "queue.db",
                max_running_jobs=10,
                max_submissions_per_minute=2,
            )
            store = JobStore(config.database_path, config)
            store.submit_job("user-1", {"n": 1})
            store.submit_job("user-1", {"n": 2})

            with self.assertRaisesRegex(QueueLimitError, "rate limit"):
                store.submit_job("user-1", {"n": 3})

            result, created = store.submit_job("user-2", {"n": 1})
            self.assertTrue(created)
            self.assertEqual(result["status"], "PENDING")

    def test_running_job_quota_is_enforced(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            config = Config(
                database_path=Path(folder) / "queue.db",
                max_running_jobs=1,
                max_submissions_per_minute=10,
            )
            store = JobStore(config.database_path, config)
            store.submit_job("user-1", {"n": 1})
            store.lease_next("worker-quota", config.lease_ms)

            with self.assertRaisesRegex(QueueLimitError, "concurrent"):
                store.submit_job("user-1", {"n": 2})


if __name__ == "__main__":
    unittest.main()

