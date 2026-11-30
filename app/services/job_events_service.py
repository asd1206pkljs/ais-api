"""Append job_events rows (design doc 03 §3.3) for the lifecycle steps of a job.

The actor comes from the audit context (user / admin / server / system), so
callers only pass the event name and its details.
"""
from sqlalchemy.ext.asyncio import AsyncSession

from app.enums import job_event
from app.repositories.job_event_repository import JobEventRepository
from app.schemas.job import JobEventRead
from app.services.audit_context import Actor, get_actor
from app.services.audit_service import jsonable

_ACTOR_TYPES = {"user", "admin", "server", "system"}


def actor_fields(actor: Actor) -> dict:
    actor_type = actor.actor_type if actor.actor_type in _ACTOR_TYPES else "system"
    return {"actor_type": actor_type, "actor_id": str(actor.user_id) if actor.user_id else None}


class JobEventsService:
    def __init__(self, repo: JobEventRepository | None = None):
        self._repo = repo or JobEventRepository()

    async def record(
        self,
        session: AsyncSession,
        job_id: int,
        event: str,
        details: dict | None = None,
        *,
        actor: Actor | None = None,
    ) -> None:
        """Insert the event; the caller's commit makes it durable."""
        if event not in job_event.ALL:
            raise ValueError(f"Unknown job event: {event}")
        await self._repo.add(session, {
            "job_id": job_id,
            "event": event,
            **actor_fields(actor or get_actor()),
            "details": jsonable(details) if details else None,
        })

    async def list_for_job(self, session: AsyncSession, job_id: int, limit: int = 200) -> list[JobEventRead]:
        rows = await self._repo.find_by_job(session, job_id, limit)
        return [JobEventRead.model_validate(r) for r in rows]


job_events = JobEventsService()
