"""HTTP API and dashboard server implemented with Python's standard library."""

from __future__ import annotations

import argparse
import json
import logging
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from .config import Config
from .database import JobStore, QueueLimitError, VALID_STATUSES


LOGGER = logging.getLogger("job_processor.api")
PACKAGE_DIR = Path(__file__).resolve().parent
MAX_BODY_BYTES = 1_048_576


def reject_non_finite_json(value: str) -> None:
    raise ValueError(f"Non-finite JSON number: {value}")


class JobProcessorServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address: tuple[str, int], store: JobStore, config: Config) -> None:
        self.store = store
        self.config = config
        super().__init__(address, JobRequestHandler)


class JobRequestHandler(BaseHTTPRequestHandler):
    server: JobProcessorServer

    def log_message(self, format: str, *args: Any) -> None:
        LOGGER.info("%s - %s", self.address_string(), format % args)

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type, Idempotency-Key")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, value: Any) -> None:
        self._send(
            status,
            json.dumps(value, separators=(",", ":"), allow_nan=False).encode("utf-8"),
            "application/json; charset=utf-8",
        )

    def _file(self, path: Path, content_type: str) -> None:
        try:
            body = path.read_bytes()
        except FileNotFoundError:
            self._json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
            return
        self._send(HTTPStatus.OK, body, content_type)

    def _authenticate(self) -> str | None:
        header = self.headers.get("Authorization", "")
        if not header:
            self._json(HTTPStatus.UNAUTHORIZED, {"error": "Missing Authorization Header"})
            return None
        if not header.startswith("Bearer "):
            self._json(HTTPStatus.FORBIDDEN, {"error": "Invalid API Key"})
            return None
        user_id = self.server.config.users.get(header[7:])
        if user_id is None:
            self._json(HTTPStatus.FORBIDDEN, {"error": "Invalid API Key"})
            return None
        return user_id

    def do_OPTIONS(self) -> None:
        self._send(HTTPStatus.NO_CONTENT, b"", "text/plain; charset=utf-8")

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path

        if path == "/":
            self._file(PACKAGE_DIR / "templates" / "index.html", "text/html; charset=utf-8")
            return
        if path == "/static/app.css":
            self._file(PACKAGE_DIR / "static" / "app.css", "text/css; charset=utf-8")
            return
        if path == "/static/app.js":
            self._file(PACKAGE_DIR / "static" / "app.js", "text/javascript; charset=utf-8")
            return
        if path == "/health":
            self._json(HTTPStatus.OK, {"status": "ok"})
            return
        if path == "/favicon.ico":
            self._send(HTTPStatus.NO_CONTENT, b"", "image/x-icon")
            return

        user_id = self._authenticate()
        if user_id is None:
            return

        try:
            if path == "/jobs":
                self._list_jobs(user_id, parsed.query)
            elif path.startswith("/jobs/"):
                self._get_job(user_id, unquote(path.removeprefix("/jobs/")))
            elif path == "/metrics":
                LOGGER.info("[METRICS_SCRAPED] user=%s", user_id)
                self._json(HTTPStatus.OK, self.server.store.metrics(user_id))
            else:
                self._json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
        except Exception:
            LOGGER.exception("Unhandled GET request error")
            self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "Internal server error"})

    def _list_jobs(self, user_id: str, query: str) -> None:
        from urllib.parse import parse_qs

        parameters = parse_qs(query)
        status = parameters.get("status", [None])[0]
        if status and status not in VALID_STATUSES:
            self._json(HTTPStatus.BAD_REQUEST, {"error": "Invalid status"})
            return
        try:
            limit = int(parameters.get("limit", ["50"])[0])
        except ValueError:
            limit = 50
        if limit <= 0:
            limit = 50
        self._json(
            HTTPStatus.OK,
            {"jobs": self.server.store.list_jobs(user_id, status, min(limit, 100))},
        )

    def _get_job(self, user_id: str, job_id: str) -> None:
        if not job_id or "/" in job_id:
            self._json(HTTPStatus.NOT_FOUND, {"error": "Job not found"})
            return
        job = self.server.store.get_job(user_id, job_id)
        if job is None:
            self._json(HTTPStatus.NOT_FOUND, {"error": "Job not found"})
            return
        LOGGER.info("[JOB_FETCHED] job_id=%s user=%s", job_id, user_id)
        self._json(HTTPStatus.OK, job)

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path != "/jobs":
            self._json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
            return

        user_id = self._authenticate()
        if user_id is None:
            return

        try:
            content_length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            content_length = 0
        if content_length <= 0:
            self._json(HTTPStatus.BAD_REQUEST, {"error": "Missing request body"})
            return
        if content_length > MAX_BODY_BYTES:
            self._json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "Request body too large"})
            return

        try:
            body = json.loads(
                self.rfile.read(content_length),
                parse_constant=reject_non_finite_json,
            )
        except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
            self._json(HTTPStatus.BAD_REQUEST, {"error": "Invalid JSON body"})
            return
        if not isinstance(body, dict) or "payload" not in body or body["payload"] is None:
            self._json(HTTPStatus.BAD_REQUEST, {"error": "Missing payload"})
            return

        idempotency_key = self.headers.get("Idempotency-Key") or None
        if idempotency_key and len(idempotency_key) > 255:
            self._json(HTTPStatus.BAD_REQUEST, {"error": "Idempotency key is too long"})
            return

        try:
            result, created = self.server.store.submit_job(
                user_id,
                body["payload"],
                idempotency_key,
            )
        except QueueLimitError as error:
            self._json(HTTPStatus.TOO_MANY_REQUESTS, {"error": str(error)})
            return
        except (TypeError, ValueError):
            self._json(HTTPStatus.BAD_REQUEST, {"error": "Payload must be valid JSON"})
            return
        except Exception:
            LOGGER.exception("Unhandled job submission error")
            self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "Internal server error"})
            return

        LOGGER.info("[JOB_SUBMITTED] job_id=%s user=%s", result["job_id"], user_id)
        self._json(HTTPStatus.CREATED if created else HTTPStatus.OK, result)


def create_server(config: Config | None = None) -> JobProcessorServer:
    resolved = config or Config()
    store = JobStore(resolved.database_path, resolved)
    return JobProcessorServer((resolved.host, resolved.port), store, resolved)


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the job processor API and dashboard")
    parser.add_argument("--host", default=None, help="Listening host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=None, help="Listening port (default: 4000)")
    parser.add_argument("--db", default=None, help="SQLite database path (default: queue.db)")
    args = parser.parse_args()

    defaults = Config()
    config = Config(
        host=args.host or defaults.host,
        port=args.port if args.port is not None else defaults.port,
        database_path=Path(args.db).resolve() if args.db else defaults.database_path,
    )
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    server = create_server(config)
    print(f"Server running on http://{config.host}:{server.server_port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping server", flush=True)
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
