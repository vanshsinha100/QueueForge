from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from job_processor.api import MAX_BODY_BYTES, create_app
from job_processor.config import Config


class ApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.config = Config(
            host="127.0.0.1",
            port=0,
            database_path=Path(self.temporary_directory.name) / "queue.db",
        )
        self.client_context = TestClient(create_app(self.config))
        self.client = self.client_context.__enter__()

    def tearDown(self) -> None:
        self.client_context.__exit__(None, None, None)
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
        response = self.client.request(
            headers=headers,
            method=method,
            url=path,
            content=data,
        )
        return response.status_code, response.json()

    def test_health_is_public(self) -> None:
        status, body = self.request("GET", "/health", api_key=None)
        self.assertEqual(status, 200)
        self.assertEqual(body, {"status": "ok"})

    def test_jobs_require_authentication(self) -> None:
        status, body = self.request("GET", "/jobs", api_key=None)
        self.assertEqual(status, 401)
        self.assertEqual(body["error"], "Missing Authorization Header")

        status, body = self.request("GET", "/jobs", api_key="not-a-real-key")
        self.assertEqual(status, 403)
        self.assertEqual(body["error"], "Invalid API Key")

    def test_dashboard_and_fastapi_documentation_are_public(self) -> None:
        dashboard = self.client.get("/")
        self.assertEqual(dashboard.status_code, 200)
        self.assertIn("Distributed Job Queue", dashboard.text)
        self.assertEqual(self.client.get("/static/app.js").status_code, 200)

        self.assertEqual(self.client.get("/docs").status_code, 200)
        schema = self.client.get("/openapi.json").json()
        self.assertEqual(schema["info"]["title"], "Distributed Job Queue API")
        self.assertIn("/jobs", schema["paths"])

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

    def test_fastapi_validation_preserves_api_error_contract(self) -> None:
        headers = {
            "Authorization": "Bearer user-1-key",
            "Content-Type": "application/json",
        }
        malformed = self.client.post("/jobs", headers=headers, content=b'{"payload":')
        self.assertEqual(malformed.status_code, 400)
        self.assertEqual(malformed.json()["error"], "Invalid JSON body")

        empty = self.client.post("/jobs", headers=headers)
        self.assertEqual(empty.status_code, 400)
        self.assertEqual(empty.json()["error"], "Missing request body")

        oversized = self.client.post(
            "/jobs",
            headers=headers,
            content=b"x" * (MAX_BODY_BYTES + 1),
        )
        self.assertEqual(oversized.status_code, 413)
        self.assertEqual(oversized.json()["error"], "Request body too large")


if __name__ == "__main__":
    unittest.main()
