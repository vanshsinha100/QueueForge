from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path

from job_processor.config import Config
from job_processor.database import JobStore
from job_processor.worker import Worker


class WorkerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.config = Config(
            database_path=Path(self.temporary_directory.name) / "queue.db",
            max_retries=2,
            lease_ms=20,
            poll_interval_ms=1,
        )
        self.store = JobStore(self.config.database_path, self.config)

    def tearDown(self) -> None:
        self.temporary_directory.cleanup()

    def test_successful_job_is_acknowledged(self) -> None:
        submitted, _ = self.store.submit_job("user-1", {"work": "ok"})
        observed_payloads = []
        worker = Worker(
            self.store,
            self.config,
            worker_id="worker-success",
            processor=lambda job: observed_payloads.append(job["payload"]),
        )

        self.assertTrue(worker.process_one())
        job = self.store.get_job("user-1", submitted["job_id"])
        self.assertEqual(job["status"], "DONE")
        self.assertEqual(job["worker_id"], "worker-success")
        self.assertEqual(observed_payloads, [{"work": "ok"}])

    def test_failures_retry_then_move_to_dlq(self) -> None:
        submitted, _ = self.store.submit_job("user-1", {"work": "fails"})

        def fail(_job: dict) -> None:
            raise RuntimeError("expected failure")

        worker = Worker(self.store, self.config, worker_id="worker-fail", processor=fail)
        worker.process_one()
        self.assertEqual(self.store.get_job("user-1", submitted["job_id"])["retry_count"], 1)
        worker.process_one()
        self.assertEqual(self.store.get_job("user-1", submitted["job_id"])["retry_count"], 2)
        worker.process_one()

        job = self.store.get_job("user-1", submitted["job_id"])
        self.assertEqual(job["status"], "DLQ")
        self.assertEqual(job["retry_count"], 2)

    def test_expired_lease_can_be_recovered_by_another_worker(self) -> None:
        submitted, _ = self.store.submit_job("user-1", {"work": "recover"})
        leased = self.store.lease_next("worker-stalled", self.config.lease_ms)
        self.assertEqual(leased["id"], submitted["job_id"])

        time.sleep(0.03)
        worker = Worker(
            self.store,
            self.config,
            worker_id="worker-recovery",
            processor=lambda _job: None,
        )
        self.assertTrue(worker.process_one())
        job = self.store.get_job("user-1", submitted["job_id"])
        self.assertEqual(job["status"], "DONE")
        self.assertEqual(job["worker_id"], "worker-recovery")


if __name__ == "__main__":
    unittest.main()

