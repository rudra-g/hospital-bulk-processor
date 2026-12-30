"""A stand-in for the Hospital Directory API, for tests and local development.

It copies what we saw on the live API on 28 and 29 December 2026, and can fail on demand:

    PUT  /_fake/settings  {"create_delay": 0, "faults": ["error", "created_no_reply"]}
    POST /_fake/restart   forgets every hospital, as the live API may do when it restarts

Each create uses up one fault from the list, in order. Creates then succeed again.
"""

import asyncio
import time
from datetime import UTC, datetime
from enum import StrEnum
from http import HTTPStatus
from typing import Annotated
from uuid import UUID

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field

MINUTE = 60  # seconds
NO_LIMIT = 100_000
LARGEST_BATCH = 20


class Fault(StrEnum):
    ERROR = "error"  # 500, nothing created
    REJECTED = "rejected"  # 422, nothing created
    BLOCKED = "blocked"  # 403 from the firewall, nothing created
    RATE_LIMITED = "rate_limited"  # 429 with Retry-After, nothing created
    CREATED_NO_REPLY = "created_no_reply"  # created, but the reply comes too late
    CREATED_LATE = "created_late"  # created only after the caller has given up


class HospitalCreate(BaseModel):
    name: Annotated[str, Field(min_length=1)]
    address: Annotated[str, Field(min_length=1)]
    phone: str | None = None
    creation_batch_id: UUID | None = None


class Hospital(HospitalCreate):
    id: int
    active: bool
    created_at: datetime


class FakeSettings(BaseModel):
    create_delay: float = 5.0
    creates_per_minute: int = NO_LIMIT  # the live API says 30, but lets 67 to 82 through
    hang_seconds: float = 30.0
    down: bool = False
    forbidden: bool = False  # as if the firewall had blocked our address
    faults: list[Fault] = []


class Directory:
    def __init__(self, settings: FakeSettings) -> None:
        self.change(settings)
        self.restart()

    def change(self, settings: FakeSettings) -> None:
        self.settings = settings
        self.recent: list[float] = []

    def restart(self) -> None:
        self.hospitals: dict[int, Hospital] = {}
        self.next_id = 1

    def add(self, new: HospitalCreate) -> Hospital:
        hospital = Hospital(
            **new.model_dump(),
            id=self.next_id,
            active=new.creation_batch_id is None,
            # The live API leaves the timezone off, so we do too.
            created_at=datetime.now(UTC).replace(tzinfo=None),
        )
        self.hospitals[hospital.id] = hospital
        self.next_id += 1
        return hospital

    def size(self, batch_id: UUID) -> int:
        return sum(h.creation_batch_id == batch_id for h in self.hospitals.values())

    def batch(self, batch_id: UUID) -> list[Hospital]:
        found = [h for h in self.hospitals.values() if h.creation_batch_id == batch_id]
        if not found:
            raise HTTPException(
                HTTPStatus.NOT_FOUND, "No hospitals found with the specified batch ID"
            )
        return found


def create_app(settings: FakeSettings | None = None) -> FastAPI:
    app = FastAPI(title="Fake Hospital Directory API")
    directory = Directory(settings or FakeSettings())

    @app.middleware("http")
    async def fail_when_down(request: Request, call_next):
        if directory.settings.down and not request.url.path.startswith("/_fake"):
            return JSONResponse(
                {"detail": "Service unavailable"}, status_code=HTTPStatus.SERVICE_UNAVAILABLE
            )
        if directory.settings.forbidden and not request.url.path.startswith("/_fake"):
            return Response("Forbidden", HTTPStatus.FORBIDDEN, media_type="text/html")
        return await call_next(request)

    @app.get("/")
    async def health_check() -> dict[str, str]:
        return {"status": "OK"}

    @app.get("/hospitals/")
    async def get_all_hospitals() -> list[Hospital]:
        return list(directory.hospitals.values())

    @app.post("/hospitals/")
    async def create_hospital(new: HospitalCreate) -> Hospital:
        config = directory.settings
        fault = config.faults.pop(0) if config.faults else None

        directory.recent = [at for at in directory.recent if at > time.monotonic() - MINUTE]
        if len(directory.recent) >= config.creates_per_minute:
            raise HTTPException(HTTPStatus.TOO_MANY_REQUESTS, "Too many requests")
        directory.recent.append(time.monotonic())
        # Checked before the slow part, as in the live API, so creates sent together can exceed it.
        if new.creation_batch_id and directory.size(new.creation_batch_id) >= LARGEST_BATCH:
            raise HTTPException(
                HTTPStatus.BAD_REQUEST, f"Batch cannot exceed {LARGEST_BATCH} hospitals"
            )

        if fault is Fault.ERROR:
            raise HTTPException(HTTPStatus.INTERNAL_SERVER_ERROR, "Internal server error")
        if fault is Fault.REJECTED:
            raise HTTPException(HTTPStatus.UNPROCESSABLE_CONTENT, "Hospital rejected")
        if fault is Fault.BLOCKED:
            return Response("Forbidden", HTTPStatus.FORBIDDEN, media_type="text/html")
        if fault is Fault.RATE_LIMITED:
            raise HTTPException(
                HTTPStatus.TOO_MANY_REQUESTS, "Too many requests", headers={"Retry-After": "1"}
            )
        if fault is Fault.CREATED_LATE:
            await asyncio.sleep(config.hang_seconds)

        await asyncio.sleep(config.create_delay)
        hospital = directory.add(new)

        if fault is Fault.CREATED_NO_REPLY:
            await asyncio.sleep(config.hang_seconds)
        return hospital

    @app.get("/hospitals/{hospital_id}")
    async def get_hospital(hospital_id: int) -> Hospital:
        if hospital_id not in directory.hospitals:
            raise HTTPException(HTTPStatus.NOT_FOUND, "Hospital not found")
        return directory.hospitals[hospital_id]

    @app.delete("/hospitals/{hospital_id}", status_code=HTTPStatus.NO_CONTENT)
    async def delete_hospital(hospital_id: int) -> Response:
        if directory.hospitals.pop(hospital_id, None) is None:
            raise HTTPException(HTTPStatus.NOT_FOUND, "Hospital not found")
        return Response(status_code=HTTPStatus.NO_CONTENT)

    @app.get("/hospitals/batch/{batch_id}")
    async def get_batch(batch_id: UUID) -> list[Hospital]:
        return directory.batch(batch_id)

    @app.patch("/hospitals/batch/{batch_id}/activate")
    async def activate_batch(batch_id: UUID) -> dict[str, int | str]:
        hospitals = directory.batch(batch_id)
        if any(h.active for h in hospitals):
            raise HTTPException(
                HTTPStatus.BAD_REQUEST,
                "Cannot activate batch: one or more hospitals in the batch are already active",
            )
        for hospital in hospitals:
            hospital.active = True
        count = len(hospitals)
        return {
            "activated_count": count,
            "message": f"Activated {count} hospital(s) with batch ID {batch_id}",
        }

    @app.delete("/hospitals/batch/{batch_id}")
    async def delete_batch(batch_id: UUID) -> dict[str, int | str]:
        hospitals = directory.batch(batch_id)
        for hospital in hospitals:
            del directory.hospitals[hospital.id]
        count = len(hospitals)
        return {
            "deleted_count": count,
            "message": f"Deleted {count} hospital(s) with batch ID {batch_id}",
        }

    @app.put("/_fake/settings")
    async def change_settings(new: FakeSettings) -> FakeSettings:
        directory.change(new)
        return new

    @app.post("/_fake/restart", status_code=HTTPStatus.NO_CONTENT)
    async def restart() -> Response:
        directory.restart()
        return Response(status_code=HTTPStatus.NO_CONTENT)

    return app


app = create_app()
