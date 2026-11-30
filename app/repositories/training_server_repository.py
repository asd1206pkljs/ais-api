import uuid
from datetime import datetime

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.enums.job_status import RUNNING_STATUSES
from app.models.job import Job
from app.models.training_server import TrainingServer
from app.repositories.base import BaseRepository


class TrainingServerRepository(BaseRepository[TrainingServer]):
    def __init__(self):
        super().__init__(TrainingServer)

    async def find_by_id(self, session: AsyncSession, entity_id) -> TrainingServer | None:
        result = await session.execute(
            select(TrainingServer).where(TrainingServer.server_id == entity_id)
        )
        return result.scalar_one_or_none()

    async def find_by_name(self, session: AsyncSession, name: str) -> TrainingServer | None:
        result = await session.execute(select(TrainingServer).where(TrainingServer.name == name))
        return result.scalar_one_or_none()

    async def find_all(self, session: AsyncSession, skip: int = 0, limit: int = 500) -> list[TrainingServer]:
        result = await session.execute(
            select(TrainingServer).order_by(TrainingServer.name).offset(skip).limit(limit)
        )
        return list(result.scalars().all())

    async def names_by_ids(self, session: AsyncSession, ids: list[uuid.UUID]) -> dict[uuid.UUID, str]:
        """{server_id: name} for the given ids (used to expose only names to users)."""
        wanted = [i for i in ids if i is not None]
        if not wanted:
            return {}
        result = await session.execute(
            select(TrainingServer.server_id, TrainingServer.name).where(TrainingServer.server_id.in_(wanted))
        )
        return {row[0]: row[1] for row in result.all()}

    async def running_jobs_by_server(self, session: AsyncSession) -> dict[uuid.UUID, int]:
        """{server_id: number of assigned/training jobs} for every server with at least one."""
        result = await session.execute(
            select(Job.assigned_server_id, func.count())
            .where(
                Job.assigned_server_id.is_not(None),
                Job.job_status.in_([s.value for s in RUNNING_STATUSES]),
            )
            .group_by(Job.assigned_server_id)
        )
        return {row[0]: row[1] for row in result.all()}

    async def count_running_jobs(self, session: AsyncSession, server_id: uuid.UUID) -> int:
        result = await session.execute(
            select(func.count())
            .select_from(Job)
            .where(
                Job.assigned_server_id == server_id,
                Job.job_status.in_([s.value for s in RUNNING_STATUSES]),
            )
        )
        return result.scalar_one()

    async def record_heartbeat(
        self,
        session: AsyncSession,
        server_id: uuid.UUID,
        *,
        now: datetime,
        resources: dict | None,
        agent_version: str | None,
        capacity: dict | None,
    ) -> None:
        """Store the heartbeat. `capacity` fills a spec column only when the admin
        left it at 0 (admin input wins). Caller commits."""
        values: dict = {"last_heartbeat_at": now, "last_resources": resources}
        if agent_version:
            values["agent_version"] = agent_version[:64]
        await session.execute(
            update(TrainingServer).where(TrainingServer.server_id == server_id).values(**values)
        )
        for column in ("gpu_count", "cpu_count", "memory_gb", "gpu_memory_gb"):
            reported = (capacity or {}).get(column)
            if isinstance(reported, int) and reported > 0:
                await session.execute(
                    update(TrainingServer)
                    .where(TrainingServer.server_id == server_id, getattr(TrainingServer, column) == 0)
                    .values({column: reported})
                )

    async def mark_assigned(self, session: AsyncSession, server_id: uuid.UUID, now: datetime) -> None:
        """Caller commits."""
        await session.execute(
            update(TrainingServer).where(TrainingServer.server_id == server_id).values(last_assigned_at=now)
        )
