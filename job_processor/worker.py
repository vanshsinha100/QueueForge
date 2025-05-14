"""Polling worker with lease, acknowledgement, retry, and DLQ behavior."""

from __future__ import annotations

import argparse
import logging
import random
import threading
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .config import Config
from .database import JobStore


LOGGER = logging.getLogger("job_processor.worker")
Processor = Callable[[dict[str, Any]], None]


class Worker:
    def __init__(
        self,
        store: JobStore,
        config: Config | None = None,
        worker_id: str | None = None,
        processor: Processor | None = None,
    ) -> None:
        self.store = store
        self.config = config or store.config
        self.worker_id = worker_id or f"worker-{str(uuid.uuid4())[:8]}"
        self.processor = processor or self.simulated_processor
        self._stop_event = threading.Event()

    @staticmethod
    def simulated_processor(job: dict[str, Any]) -> None:
        """Replace this function with real application work."""
        time.sleep(1 + random.random() * 2)
        if random.random() < 0.3:
            raise RuntimeError("Simulated job failure")

    def process_one(self) -> bool:
        job = self.store.lease_next(self.worker_id, self.config.lease_ms)
        if job is None:
            return False

        LOGGER.info("[JOB_PROCESSING] job_id=%s worker=%s", job["id"], self.worker_id)
        try:
            self.processor(job)
        except Exception as error:
            LOGGER.error(
                "[JOB_FAILED] job_id=%s worker=%s error=%s",
                job["id"],
                self.worker_id,
                error,
            )
            outcome = self.store.mark_failed(job["id"], self.worker_id)
            if outcome is None:
                LOGGER.warning("[LEASE_LOST] job_id=%s worker=%s", job["id"], self.worker_id)
            elif outcome[0] == "DLQ":
                LOGGER.info("[JOB_DLQ] job_id=%s", job["id"])
            else:
                LOGGER.info("[JOB_RETRY] job_id=%s retry=%s", job["id"], outcome[1])
        else:
            if self.store.mark_done(job["id"], self.worker_id):
                LOGGER.info("[JOB_DONE] job_id=%s worker=%s", job["id"], self.worker_id)
            else:
                LOGGER.warning("[LEASE_LOST] job_id=%s worker=%s", job["id"], self.worker_id)
        return True

    def run_forever(self) -> None:
        LOGGER.info("Worker started: %s", self.worker_id)
        while not self._stop_event.is_set():
            if not self.process_one():
                self._stop_event.wait(self.config.poll_interval_ms / 1_000)

    def stop(self) -> None:
        self._stop_event.set()


def main() -> None:
    parser = argparse.ArgumentParser(description="Run a polling job processor worker")
    parser.add_argument("--db", default=None, help="SQLite database path (default: queue.db)")
    parser.add_argument("--worker-id", default=None, help="Optional stable worker identifier")
    args = parser.parse_args()

    defaults = Config()
    config = Config(database_path=Path(args.db).resolve() if args.db else defaults.database_path)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    worker = Worker(JobStore(config.database_path, config), config, args.worker_id)
    try:
        worker.run_forever()
    except KeyboardInterrupt:
        print("\nStopping worker", flush=True)
        worker.stop()


if __name__ == "__main__":
    main()

