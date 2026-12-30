"""Protects the service from uploads that are too big or too frequent."""

from datetime import timedelta

from fastapi import Request
from sqlalchemy import delete
from sqlalchemy.dialects.postgresql import insert
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.config import BYTES_PER_KB, get_settings
from app.db import UploadCount, now, session
from app.errors import ApiError, Code

# A multipart upload is a little larger than the file inside it.
MULTIPART_ALLOWANCE = 16 * BYTES_PER_KB
MINUTE = timedelta(minutes=1)


class BodyLimit:
    """Stops reading once a request is too big, whatever size it claims to be.

    FastAPI saves a whole upload before our code sees it, so checking the file later is too late.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        limit = get_settings().max_file_bytes + MULTIPART_ALLOWANCE
        received = 0

        async def counted() -> Message:
            nonlocal received
            message = await receive()
            received += len(message.get("body", b""))
            if received > limit:
                raise file_too_large()
            return message

        await self.app(scope, counted, send)


def file_too_large() -> ApiError:
    return ApiError(Code.FILE_TOO_LARGE, limit=get_settings().max_file_kb)


def client_address(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def limit_uploads(request: Request) -> None:
    """Counts the uploads, checks, resumes and cancels of each address, minute by minute."""
    this_minute = {
        "client": client_address(request),
        "minute": now().replace(second=0, microsecond=0),
    }
    count = (
        insert(UploadCount)
        .values(**this_minute, count=1)
        .on_conflict_do_update(
            index_elements=list(this_minute), set_={"count": UploadCount.count + 1}
        )
        .returning(UploadCount.count)
    )
    with session() as db, db.begin():
        sent = db.scalar(count)
    if sent > get_settings().uploads_per_minute:
        raise ApiError(Code.TOO_MANY_UPLOADS, retry_after=MINUTE.seconds)


def forget_old_counts() -> None:
    with session() as db, db.begin():
        db.execute(delete(UploadCount).where(UploadCount.minute < now() - MINUTE))
