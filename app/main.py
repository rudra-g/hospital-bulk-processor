"""The web app. `python -m app.main` starts it in several processes."""

import hashlib
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from http import HTTPStatus
from pathlib import Path

import structlog
import uvicorn
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from sqlalchemy import text
from starlette.exceptions import HTTPException

from app import api, metrics
from app.config import SECONDS_DECIMALS, get_settings
from app.db import DATABASE_DOWN, engine
from app.directory import directory
from app.errors import STATUS, ApiError, Code, ErrorReply, Problem, problem
from app.limits import BodyLimit, client_address
from app.logs import configure_logs

settings = get_settings()
# Runs on import, so that Uvicorn's startup lines are JSON too.
configure_logs(settings.log_level)
log = structlog.get_logger(__name__)
STATIC = Path(__file__).parent / "static"
DATABASE_RETRY_SECONDS = 10
PORT = 8000
# Longer than Caddy keeps idle connections (2 min). Otherwise we could close one just as Caddy sends
# a request on it, and the user would get an error.
KEEP_IDLE_CONNECTIONS_SECONDS = 130
# A process that is only busy should not be replaced.
PROCESS_MAY_BE_BUSY_SECONDS = 30
HEALTH = "/health"
VISITOR_CODE_BYTES = 8
METHODS = {"GET", "HEAD", "POST", "DELETE", "OPTIONS"}


# Browsers may still keep a copy, but must ask whether it changed. Without this, they can go on
# showing an old page after an update.
FRESH = {"Cache-Control": "no-cache"}


class FreshFiles(StaticFiles):
    def file_response(self, *args: object, **kwargs: object) -> Response:
        response = super().file_response(*args, **kwargs)
        response.headers.update(FRESH)
        return response


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    # Make these before any thread needs them, or threads that start together make one each.
    engine()
    directory()
    yield


app = FastAPI(
    lifespan=lifespan,
    title="Hospital Bulk Processor",
    description="Creates hospitals in bulk from a CSV through the Hospital Directory API.",
    responses={"4XX": {"model": ErrorReply}, "5XX": {"model": ErrorReply}},
)
app.include_router(api.router)
app.mount("/static", FreshFiles(directory=STATIC))
app.add_middleware(BodyLimit)


@app.middleware("http")
async def measure(request: Request, call_next):
    started = time.monotonic()
    status = HTTPStatus.INTERNAL_SERVER_ERROR
    try:
        response = await call_next(request)
        status = response.status_code
        return response
    finally:
        seconds = time.monotonic() - started
        # The route's pattern, not the real path, or every batch would become its own series.
        route = getattr(request.scope.get("route"), "path", "unknown")
        # Clients can invent methods, and each would become its own series too.
        method = request.method if request.method in METHODS else "other"
        metrics.HTTP_SECONDS.labels(method, route, int(status)).observe(seconds)
        if route != HEALTH:  # Docker asks every few seconds
            write = log.error if status >= HTTPStatus.INTERNAL_SERVER_ERROR else log.info
            write(
                "request",
                method=method,
                path=request.url.path,
                status=int(status),
                seconds=round(seconds, SECONDS_DECIMALS),
                visitor=visitor_code(client_address(request)),
                via="page" if sent_by_our_page(request) else "direct",
            )


def visitor_code(address: str) -> str:
    """The same for every request from one address, without giving the address away."""
    # There are few enough addresses to try them all, so the code also needs a secret.
    secret = settings.database_url.encode()[: hashlib.blake2b.MAX_KEY_SIZE]
    return hashlib.blake2b(address.encode(), key=secret, digest_size=VISITOR_CODE_BYTES).hexdigest()


def sent_by_our_page(request: Request) -> bool:
    """Browsers say which page a request comes from. Scripts, and /docs, do not name our page."""
    page = request.headers.get("referer", "").partition("?")[0]
    return page.endswith(f"//{request.url.netloc}/")


@app.get("/", include_in_schema=False)
def home() -> FileResponse:
    # Only our own files may run on this page, whatever an uploaded CSV contains.
    policy = "default-src 'self'; base-uri 'none'; frame-ancestors 'none'"
    headers = {"Content-Security-Policy": policy, **FRESH}
    return FileResponse(STATIC / "index.html", headers=headers)


class Health(BaseModel):
    status: str


def ping_postgres() -> None:
    with engine().connect() as connection:
        connection.execute(text("SELECT 1"))


@app.head(HEALTH, include_in_schema=False)  # some uptime checkers use it
@app.get(
    HEALTH,
    summary="Check the service",
    tags=["health"],
    responses={HTTPStatus.SERVICE_UNAVAILABLE: {"model": Health}},
)
def health(response: Response) -> Health:
    """Everything depends on Postgres, so that is what this checks."""
    try:
        ping_postgres()
    except Exception as error:
        log.warning("health_check_failed", error=type(error).__name__)
        response.status_code = HTTPStatus.SERVICE_UNAVAILABLE
        return Health(status="unavailable")
    return Health(status="ok")


def reply(why: Problem, headers: dict | None = None, status: int | None = None) -> JSONResponse:
    return JSONResponse(ErrorReply(error=why).model_dump(), status or STATUS[why.code], headers)


@app.exception_handler(ApiError)
async def refused(_: Request, error: ApiError) -> JSONResponse:
    return reply(error.problem, error.headers)


@app.exception_handler(HTTPException)
async def http_error(_: Request, error: HTTPException) -> JSONResponse:
    why = problem(Code.INVALID_REQUEST, reason=f"{error.detail}.")
    return reply(why, error.headers, error.status_code)


@app.exception_handler(RequestValidationError)
async def invalid_request(_: Request, error: RequestValidationError) -> JSONResponse:
    faults = "; ".join(f"{fault['loc'][-1]}: {fault['msg']}" for fault in error.errors())
    return reply(problem(Code.INVALID_REQUEST, reason=f"{faults}."))


async def database_error(_: Request, error: Exception) -> JSONResponse:
    log.error("database_error", error=str(error))
    headers = {"Retry-After": str(DATABASE_RETRY_SECONDS)}
    return reply(problem(Code.DATABASE_UNAVAILABLE), headers)


for kind in DATABASE_DOWN:
    app.add_exception_handler(kind, database_error)


@app.exception_handler(Exception)
async def unexpected(_: Request, error: Exception) -> JSONResponse:
    # Uvicorn logs the traceback itself.
    return reply(problem(Code.INTERNAL_ERROR))


def main() -> None:
    # This process only looks after the others, so it can speak for all of them.
    metrics.serve()
    uvicorn.run(
        "app.main:app",
        host="0.0.0.0",
        port=PORT,
        workers=settings.web_processes,
        log_config=None,  # keeps our JSON logs
        access_log=False,  # `measure` logs every request, and says more
        timeout_keep_alive=KEEP_IDLE_CONNECTIONS_SECONDS,
        timeout_worker_healthcheck=PROCESS_MAY_BE_BUSY_SECONDS,
    )


if __name__ == "__main__":
    main()
