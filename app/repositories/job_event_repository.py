from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.job_event import JobEvent


class JobEventRepository:
    async def add(self, session: AsyncSession, data: dict) -> JobEvent:
        """Insert one event. Caller commits (events ride along with the state
        change they describe, so both land or neither does)."""
        row = JobEvent(**data)
        session.add(row)
        await session.flush()
        return row

    async def find_by_job(self, session: AsyncSession, job_id: int, limit: int = 200) -> list[JobEvent]:
        """Newest first."""
        result = await session.execute(
            select(JobEvent)
            .where(JobEvent.job_id == job_id)
            .order_by(JobEvent.created_at.desc(), JobEvent.event_id.desc())
            .limit(limit)
        )
        return list(result.scalars().all())
