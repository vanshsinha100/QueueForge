from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from job_processor.api import create_server
from job_processor.config import Config


class ApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.config = Config(
            host="127.0.0.1",
            port=0,
            database_path=Path(self.temporary_directory.name) / "queue.db",
        )
        self.server = create_server(self.config)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.temporary_directory.cleanup()

    def request(
        self,
        method: str,
        path: str,
        body: object | None = None,
        api_key: str | None = "user-1-key",
        extra_headers: dict[str, str] | None = None,
    ) -> tuple[int, dict]:
        headers = dict(extra_headers or {})
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode()
        request = urllib.request.Request(
            self.base_url + path,
            data=data,
            headers=headers,
            method=method,
        )
        try:
            response = urllib.request.urlopen(request, timeout=2)
        except urllib.error.HTTPError as error:
            try:
                return error.code, json.loads(error.read())
            finally:
                error.close()
        with response:
            return response.status, json.loads(response.read())

    def test_health_is_public(self) -> None:
        status, body = self.request("GET", "/health", api_key=None)
        self.assertEqual(status, 200)
        self.assertEqual(body, {"status": "ok"})

    def test_jobs_require_authentication(self) -> None:
        status, body = self.request("GET", "/jobs", api_key=None)
        self.assertEqual(status, 401)
        self.assertEqual(body["error"], "Missing Authorization Header")

    def test_submit_list_get_and_metrics(self) -> None:
        status, submitted = self.request("POST", "/jobs", {"payload": {"value": 42}})
        self.assertEqual(status, 201)
        self.assertEqual(submitted["status"], "PENDING")

        status, listed = self.request("GET", "/jobs")
        self.assertEqual(status, 200)
        self.assertEqual([job["id"] for job in listed["jobs"]], [submitted["job_id"]])

        status, detail = self.request("GET", f"/jobs/{submitted['job_id']}")
        self.assertEqual(status, 200)
        self.assertEqual(detail["payload"], {"value": 42})

        status, metrics = self.request("GET", "/metrics")
        self.assertEqual(status, 200)
        self.assertEqual(metrics["total_jobs"], 1)
        self.assertEqual(metrics["pending_jobs"], 1)
        self.assertIn("generated_at", metrics)

    def test_idempotency_key_returns_original_job(self) -> None:
        headers = {"Idempotency-Key": "same-request"}
        first_status, first = self.request("POST", "/jobs", {"payload": {"n": 1}}, extra_headers=headers)
        second_status, second = self.request("POST", "/jobs", {"payload": {"n": 2}}, extra_headers=headers)

        self.assertEqual(first_status, 201)
        self.assertEqual(second_status, 200)
        self.assertEqual(second["job_id"], first["job_id"])
        self.assertTrue(second["idempotent"])

    def test_users_cannot_see_each_others_jobs(self) -> None:
        _, submitted = self.request("POST", "/jobs", {"payload": {"private": True}})

        status, listed = self.request("GET", "/jobs", api_key="user-2-key")
        self.assertEqual(status, 200)
        self.assertEqual(listed["jobs"], [])

        status, _ = self.request("GET", f"/jobs/{submitted['job_id']}", api_key="user-2-key")
        self.assertEqual(status, 404)

    def test_rejects_missing_payload_and_invalid_status(self) -> None:
        status, _ = self.request("POST", "/jobs", {"wrong": "shape"})
        self.assertEqual(status, 400)
        status, _ = self.request("GET", "/jobs?status=UNKNOWN")
        self.assertEqual(status, 400)

    def test_rejects_non_standard_json_numbers(self) -> None:
        status, _ = self.request("POST", "/jobs", {"payload": float("nan")})
        self.assertEqual(status, 400)


if __name__ == "__main__":
    unittest.main()
