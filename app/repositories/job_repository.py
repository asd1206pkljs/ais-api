import uuid
from datetime import datetime

from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.enums import JobStatus
from app.enums.job_status import RUNNING_STATUSES
from app.models.job import Job
from app.models.training_server import TrainingServer
from app.models.user import User
from app.repositories.access_filters import shared_with
from app.repositories.base import BaseRepository

_RUNNING = [s.value for s in RUNNING_STATUSES]


class JobRepository(BaseRepository[Job]):
    def __init__(self):
        super().__init__(Job)

    async def find_by_id(self, session: AsyncSession, entity_id: int) -> Job | None:
        result = await session.execute(select(Job).where(Job.job_id == entity_id))
        return result.scalar_one_or_none()

    async def find_all_newest_with_user(
        self, session: AsyncSession, skip: int = 0, limit: int = 100
    ) -> list[tuple[Job, str]]:
        """(job, user_email) for all jobs, newest first — used for admin listing."""
        result = await session.execute(
            select(Job, User.user_email)
            .join(User, Job.user_id == User.user_id)
            .order_by(Job.created_at.desc())
            .offset(skip)
            .limit(limit)
        )
        return [(row[0], row[1]) for row in result.all()]

    async def find_by_id_with_user(
        self, session: AsyncSession, entity_id: int
    ) -> tuple[Job, str] | None:
        """Return (job, user_email) for a single job, or None if missing."""
        result = await session.execute(
            select(Job, User.user_email)
            .join(User, Job.user_id == User.user_id)
            .where(Job.job_id == entity_id)
        )
        row = result.first()
        return (row[0], row[1]) if row else None

    async def find_by_statuses_with_user(
        self,
        session: AsyncSession,
        statuses: list[JobStatus],
        skip: int = 0,
        limit: int = 10,
    ) -> list[tuple[Job, str]]:
        """Return (job, user_email) tuples filtered by status, newest first."""
        status_values = [s.value for s in statuses]
        result = await session.execute(
            select(Job, User.user_email)
            .join(User, Job.user_id == User.user_id)
            .where(Job.job_status.in_(status_values))
            .order_by(Job.created_at.desc())
            .offset(skip)
            .limit(limit)
        )
        return [(row[0], row[1]) for row in result.all()]

    async def count_by_statuses(
        self, session: AsyncSession, statuses: list[JobStatus]
    ) -> int:
        status_values = [s.value for s in statuses]
        result = await session.execute(
            select(func.count())
            .select_from(Job)
            .where(Job.job_status.in_(status_values))
        )
        return result.scalar_one()

    async def find_by_user_id(
        self, session: AsyncSession, user_id: uuid.UUID, skip: int = 0, limit: int = 100
    ) -> list[Job]:
        result = await session.execute(
            select(Job).where(Job.user_id == user_id).offset(skip).limit(limit)
        )
        return list(result.scalars().all())

    async def count_by_user_id(self, session: AsyncSession, user_id: uuid.UUID) -> int:
        result = await session.execute(
            select(func.count()).select_from(Job).where(Job.user_id == user_id)
        )
        return result.scalar_one()

    @staticmethod
    def _accessible_filter(user_id: uuid.UUID, principals: list[str]):
        return (Job.user_id == user_id) | shared_with(Job.job_id, "job", principals)

    async def find_accessible_by_user(
        self,
        session: AsyncSession,
        user_id: uuid.UUID,
        principals: list[str],
        skip: int = 0,
        limit: int = 100,
    ) -> list[Job]:
        result = await session.execute(
            select(Job)
            .where(self._accessible_filter(user_id, principals))
            .order_by(Job.created_at.desc())
            .offset(skip)
            .limit(limit)
        )
        return list(result.scalars().all())

    async def count_accessible_by_user(
        self, session: AsyncSession, user_id: uuid.UUID, principals: list[str]
    ) -> int:
        result = await session.execute(
            select(func.count()).select_from(Job).where(self._accessible_filter(user_id, principals))
        )
        return result.scalar_one()

    async def try_transition_status(
        self,
        session: AsyncSession,
        job_id: int,
        from_status: JobStatus,
        to_status: JobStatus,
    ) -> bool:
        """Atomically transition status from `from_status` to `to_status`.

        Returns True if the row was updated. False means the job is no longer
        in `from_status` (status changed in between) or does not exist.
        Caller is responsible for commit/rollback.
        """
        result = await session.execute(
            update(Job)
            .where(Job.job_id == job_id, Job.job_status == from_status.value)
            .values(job_status=to_status.value)
        )
        return result.rowcount > 0

    async def try_claim(
        self, session: AsyncSession, job_id: int, claimed_by: str
    ) -> bool:
        """Atomically claim a pending job for a training server.

        pending → training 전이와 `claimed_by` 기록을 조건부 UPDATE 한 번으로
        수행한다. False면 다른 서버가 먼저 잡았거나 job이 pending이 아님.
        Caller is responsible for commit/rollback.
        """
        result = await session.execute(
            update(Job)
            .where(Job.job_id == job_id, Job.job_status == JobStatus.PENDING.value)
            .values(job_status=JobStatus.TRAINING.value, claimed_by=claimed_by)
        )
        return result.rowcount > 0

    # --- scheduler / agent queries (design doc 03 §5, §8) ---------------------------------

    async def find_assigned_to_server(self, session: AsyncSession, server_id: uuid.UUID) -> list[Job]:
        """Jobs the scheduler handed to this server that the agent has not started."""
        result = await session.execute(
            select(Job)
            .where(Job.assigned_server_id == server_id, Job.job_status == JobStatus.ASSIGNED.value)
            .order_by(Job.assigned_at, Job.job_id)
        )
        return list(result.scalars().all())

    async def find_cancel_requested_ids(self, session: AsyncSession, server_id: uuid.UUID) -> list[int]:
        result = await session.execute(
            select(Job.job_id)
            .where(
                Job.assigned_server_id == server_id,
                Job.job_status == JobStatus.TRAINING.value,
                Job.cancel_requested.is_(True),
            )
            .order_by(Job.job_id)
        )
        return [row[0] for row in result.all()]

    async def find_pending(self, session: AsyncSession, limit: int = 1000) -> list[Job]:
        """Queue order: priority desc, then oldest first."""
        result = await session.execute(
            select(Job)
            .where(Job.job_status == JobStatus.PENDING.value)
            .order_by(Job.priority.desc(), Job.created_at.asc(), Job.job_id.asc())
            .limit(limit)
        )
        return list(result.scalars().all())

    async def find_running_on_servers(self, session: AsyncSession, server_ids: list[uuid.UUID]) -> list[Job]:
        if not server_ids:
            return []
        result = await session.execute(
            select(Job)
            .where(Job.assigned_server_id.in_(server_ids), Job.job_status.in_(_RUNNING))
            .order_by(Job.job_id)
        )
        return list(result.scalars().all())

    async def find_assigned_before(self, session: AsyncSession, before: datetime) -> list[Job]:
        """Assigned jobs whose agent did not start them in time."""
        result = await session.execute(
            select(Job)
            .where(Job.job_status == JobStatus.ASSIGNED.value, Job.assigned_at < before)
            .order_by(Job.job_id)
        )
        return list(result.scalars().all())

    async def try_assign(
        self, session: AsyncSession, job_id: int, server_id: uuid.UUID, now: datetime
    ) -> bool:
        """pending -> assigned in one conditional UPDATE; False when the job was
        taken or changed meanwhile. Caller commits."""
        result = await session.execute(
            update(Job)
            .where(Job.job_id == job_id, Job.job_status == JobStatus.PENDING.value)
            .values(job_status=JobStatus.ASSIGNED.value, assigned_server_id=server_id, assigned_at=now)
        )
        return result.rowcount > 0

    async def try_update_if_status(
        self, session: AsyncSession, job_id: int, from_statuses: list[str], values: dict
    ) -> bool:
        """Apply `values` only while the job is in one of `from_statuses`. Caller commits."""
        result = await session.execute(
            update(Job)
            .where(Job.job_id == job_id, Job.job_status.in_(from_statuses))
            .values(**values)
        )
        return result.rowcount > 0

    async def count_active_by_user_kind(self, session: AsyncSession, user_id: uuid.UUID, kind: str) -> int:
        """Jobs of `kind` for the user that are queued or running."""
        result = await session.execute(
            select(func.count())
            .select_from(Job)
            .where(Job.user_id == user_id, Job.kind == kind,
                   Job.job_status.in_([JobStatus.PENDING.value, *_RUNNING]))
        )
        return result.scalar_one()

    async def count_by_status(self, session: AsyncSession) -> dict[str, int]:
        result = await session.execute(select(Job.job_status, func.count()).group_by(Job.job_status))
        return {row[0]: row[1] for row in result.all()}

    async def find_latest_for_simulator(
        self, session: AsyncSession, simulator_id: uuid.UUID, user_id: uuid.UUID, kind: str
    ) -> Job | None:
        result = await session.execute(
            select(Job)
            .where(Job.simulator_id == simulator_id, Job.user_id == user_id, Job.kind == kind)
            .order_by(Job.created_at.desc(), Job.job_id.desc())
            .limit(1)
        )
        return result.scalar_one_or_none()

    @staticmethod
    def _admin_filters(status: str | None, server_id: uuid.UUID | None, user_id: uuid.UUID | None, q: str | None) -> list:
        conditions = []
        if status:
            conditions.append(Job.job_status == status)
        if server_id is not None:
            conditions.append(Job.assigned_server_id == server_id)
        if user_id is not None:
            conditions.append(Job.user_id == user_id)
        if q:
            escaped = q.strip().lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            pattern = f"%{escaped}%"
            conditions.append(or_(
                func.lower(Job.job_name).like(pattern, escape="\\"),
                func.lower(User.user_email).like(pattern, escape="\\"),
            ))
        return conditions

    async def search_admin(
        self,
        session: AsyncSession,
        *,
        status: str | None = None,
        server_id: uuid.UUID | None = None,
        user_id: uuid.UUID | None = None,
        q: str | None = None,
        skip: int = 0,
        limit: int = 100,
    ) -> list[tuple[Job, str, str | None]]:
        """(job, owner email, assigned server name) newest first for the admin console."""
        result = await session.execute(
            select(Job, User.user_email, TrainingServer.name)
            .join(User, Job.user_id == User.user_id)
            .outerjoin(TrainingServer, Job.assigned_server_id == TrainingServer.server_id)
            .where(*self._admin_filters(status, server_id, user_id, q))
            .order_by(Job.created_at.desc(), Job.job_id.desc())
            .offset(skip)
            .limit(limit)
        )
        return [(row[0], row[1], row[2]) for row in result.all()]

    async def count_admin(
        self,
        session: AsyncSession,
        *,
        status: str | None = None,
        server_id: uuid.UUID | None = None,
        user_id: uuid.UUID | None = None,
        q: str | None = None,
    ) -> int:
        result = await session.execute(
            select(func.count())
            .select_from(Job)
            .join(User, Job.user_id == User.user_id)
            .where(*self._admin_filters(status, server_id, user_id, q))
        )
        return result.scalar_one()
