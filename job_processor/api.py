"""FastAPI application for the job queue REST API and dashboard."""

from __future__ import annotations

import argparse
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any

import uvicorn
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, field_validator
from starlette.exceptions import HTTPException as StarletteHTTPException

from .config import Config
from .database import JobStore, QueueLimitError, VALID_STATUSES


LOGGER = logging.getLogger("job_processor.api")
PACKAGE_DIR = Path(__file__).resolve().parent
MAX_BODY_BYTES = 1_048_576


class JobSubmissionRequest(BaseModel):
    """A JSON value to enqueue for asynchronous processing."""

    payload: Any

    @field_validator("payload")
    @classmethod
    def payload_must_not_be_null(cls, value: Any) -> Any:
        if value is None:
            raise ValueError("payload cannot be null")
        return value


def get_store(request: Request) -> JobStore:
    return request.app.state.store


def authenticate(
    request: Request,
    authorization: Annotated[str | None, Header()] = None,
) -> str:
    """Resolve a prototype bearer key to its user without leaking valid keys."""
    if not authorization:
        raise HTTPException(status_code=401, detail="Missing Authorization Header")
    if not authorization.startswith("Bearer "):
        raise HTTPException(status_code=403, detail="Invalid API Key")
    user_id = request.app.state.config.users.get(authorization[7:])
    if user_id is None:
        raise HTTPException(status_code=403, detail="Invalid API Key")
    return user_id


AuthenticatedUser = Annotated[str, Depends(authenticate)]
Store = Annotated[JobStore, Depends(get_store)]


def create_app(config: Config | None = None) -> FastAPI:
    """Build an isolated FastAPI application, suitable for tests or serving."""
    resolved = config or Config()

    @asynccontextmanager
    async def lifespan(application: FastAPI):
        application.state.store = JobStore(resolved.database_path, resolved)
        yield

    application = FastAPI(
        title="Distributed Job Queue API",
        summary="Submit, inspect, and monitor durable asynchronous jobs.",
        version="1.0.0",
        lifespan=lifespan,
    )
    application.state.config = resolved

    application.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=False,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "Idempotency-Key"],
    )

    @application.middleware("http")
    async def reject_oversized_requests(request: Request, call_next):
        content_length = request.headers.get("content-length")
        if request.method in {"POST", "PUT", "PATCH"} and content_length:
            try:
                too_large = int(content_length) > MAX_BODY_BYTES
            except ValueError:
                too_large = False
            if too_large:
                return JSONResponse(
                    status_code=413,
                    content={"error": "Request body too large"},
                )
        return await call_next(request)

    @application.exception_handler(StarletteHTTPException)
    async def handle_http_error(_request: Request, error: StarletteHTTPException) -> JSONResponse:
        detail = error.detail if isinstance(error.detail, str) else "Request failed"
        if error.status_code == 404 and detail == "Not Found":
            detail = "Not found"
        return JSONResponse(
            status_code=error.status_code,
            content={"error": detail},
            headers=error.headers,
        )

    @application.exception_handler(RequestValidationError)
    async def handle_validation_error(
        _request: Request,
        error: RequestValidationError,
    ) -> JSONResponse:
        errors = error.errors()
        if any(item.get("type") == "json_invalid" for item in errors):
            message = "Invalid JSON body"
        elif any(tuple(item.get("loc", ())) == ("body",) for item in errors):
            message = "Missing request body"
        elif any("payload" in item.get("loc", ()) for item in errors):
            message = "Missing payload"
        else:
            message = "Invalid request"
        return JSONResponse(status_code=400, content={"error": message})

    @application.exception_handler(Exception)
    async def handle_unexpected_error(_request: Request, error: Exception) -> JSONResponse:
        LOGGER.exception("Unhandled API request error", exc_info=error)
        return JSONResponse(
            status_code=500,
            content={"error": "Internal server error"},
        )

    @application.get("/", include_in_schema=False)
    def dashboard() -> FileResponse:
        return FileResponse(PACKAGE_DIR / "templates" / "index.html")

    @application.get("/favicon.ico", include_in_schema=False, status_code=204)
    def favicon() -> Response:
        return Response(status_code=204)

    @application.get("/health", tags=["System"])
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @application.get("/jobs", tags=["Jobs"])
    def list_jobs(
        user_id: AuthenticatedUser,
        store: Store,
        status: Annotated[str | None, Query(description="Filter by job status")] = None,
        limit: Annotated[str, Query(description="Maximum results, capped at 100")] = "50",
    ) -> dict[str, list[dict[str, Any]]]:
        if status and status not in VALID_STATUSES:
            raise HTTPException(status_code=400, detail="Invalid status")
        try:
            resolved_limit = int(limit)
        except ValueError:
            resolved_limit = 50
        if resolved_limit <= 0:
            resolved_limit = 50
        return {"jobs": store.list_jobs(user_id, status, min(resolved_limit, 100))}

    @application.get("/jobs/{job_id}", tags=["Jobs"])
    def get_job(job_id: str, user_id: AuthenticatedUser, store: Store) -> dict[str, Any]:
        job = store.get_job(user_id, job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="Job not found")
        LOGGER.info("[JOB_FETCHED] job_id=%s user=%s", job_id, user_id)
        return job

    @application.post(
        "/jobs",
        tags=["Jobs"],
        status_code=201,
        responses={200: {"description": "Existing idempotent submission"}},
    )
    def submit_job(
        request_body: JobSubmissionRequest,
        user_id: AuthenticatedUser,
        store: Store,
        idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
    ) -> Response:
        if idempotency_key:
            idempotency_key = idempotency_key.strip() or None
        if idempotency_key and len(idempotency_key) > 255:
            raise HTTPException(status_code=400, detail="Idempotency key is too long")

        try:
            result, created = store.submit_job(
                user_id,
                request_body.payload,
                idempotency_key,
            )
        except QueueLimitError as error:
            raise HTTPException(status_code=429, detail=str(error)) from error
        except (TypeError, ValueError) as error:
            raise HTTPException(status_code=400, detail="Payload must be valid JSON") from error

        LOGGER.info("[JOB_SUBMITTED] job_id=%s user=%s", result["job_id"], user_id)
        return JSONResponse(status_code=201 if created else 200, content=result)

    @application.get("/metrics", tags=["Monitoring"])
    def metrics(user_id: AuthenticatedUser, store: Store) -> dict[str, int]:
        LOGGER.info("[METRICS_SCRAPED] user=%s", user_id)
        return store.metrics(user_id)

    application.mount(
        "/static",
        StaticFiles(directory=PACKAGE_DIR / "static"),
        name="static",
    )
    return application


app = create_app()


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the FastAPI job processor and dashboard")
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
    print(f"FastAPI server running on http://{config.host}:{config.port}", flush=True)
    uvicorn.run(create_app(config), host=config.host, port=config.port, log_level="info")


if __name__ == "__main__":
    main()
