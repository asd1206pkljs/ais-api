"""Background scheduler (design doc 03 §8): one tick re-queues jobs of offline
servers, returns timed-out assignments to pending and assigns pending jobs to
free servers. Started from main.lifespan when ENABLE_SCHEDULER is on.

    python -m app.services.scheduler_service   # one tick by hand
"""
import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import settings
from app.enums import JobStatus, ResourceType, ServerStatus, job_event
from app.enums import audit_action as act
from app.repositories.job_repository import JobRepository
from app.repositories.training_server_repository import TrainingServerRepository
from app.schemas.server import SchedulerStatus
from app.services.audit_context import SYSTEM, set_actor
from app.services.audit_service import AuditService, audit
from app.services.job_events_service import JobEventsService, job_events
from app.services.job_transition_service import JobTransitionService, job_transitions
from app.services.scheduler_rules import QueuedJob, ServerSlot, is_online, plan_assignments

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class TickReport:
    offline_requeued: int = 0
    offline_failed: int = 0
    assign_timeouts: int = 0
    assigned: int = 0


@dataclass(frozen=True)
class SchedulerState:
    last_run_at: datetime | None = None
    last_report: TickReport | None = None


# Replaced wholesale by each tick (read by GET /admin/scheduler).
_state = SchedulerState()


def scheduler_state() -> SchedulerState:
    return _state


def _set_state(state: SchedulerState) -> None:
    global _state
    _state = state


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Scheduler:
    def __init__(
        self,
        job_repo: JobRepository | None = None,
        server_repo: TrainingServerRepository | None = None,
        transitions: JobTransitionService = job_transitions,
        events: JobEventsService = job_events,
        audit_svc: AuditService = audit,
    ):
        self._jobs = job_repo or JobRepository()
        self._servers = server_repo or TrainingServerRepository()
        self._transitions = transitions
        self._events = events
        self._audit = audit_svc

    async def tick(self, session: AsyncSession, now: datetime | None = None) -> TickReport:
        now = now or utcnow()
        set_actor(SYSTEM)
        requeued, failed = await self._handle_offline_servers(session, now)
        timeouts = await self._handle_assign_timeouts(session, now)
        assigned = await self._assign_pending(session, now)
        report = TickReport(offline_requeued=requeued, offline_failed=failed, assign_timeouts=timeouts,
                            assigned=assigned)
        _set_state(SchedulerState(last_run_at=now, last_report=report))
        return report

    async def _handle_offline_servers(self, session: AsyncSession, now: datetime) -> tuple[int, int]:
        servers = await self._servers.find_all(session)
        offline = {s.server_id: s.name for s in servers
                   if not is_online(s.last_heartbeat_at, now, settings.SERVER_OFFLINE_REQUEUE_SEC)}
        requeued = failed = 0
        for job in await self._jobs.find_running_on_servers(session, list(offline)):
            fresh = await self._transitions.server_offline(
                session, job, job.assigned_server_id, offline.get(job.assigned_server_id))
            if fresh.job_status == JobStatus.PENDING.value:
                requeued += 1
            else:
                failed += 1
        return requeued, failed

    async def _handle_assign_timeouts(self, session: AsyncSession, now: datetime) -> int:
        before = now - timedelta(seconds=settings.ASSIGN_TIMEOUT_SEC)
        count = 0
        stale = await self._jobs.find_assigned_before(session, before)
        names = await self._servers.names_by_ids(session, [j.assigned_server_id for j in stale]) if stale else {}
        for job in stale:
            moved = await self._jobs.try_update_if_status(session, job.job_id, [JobStatus.ASSIGNED.value], {
                "job_status": JobStatus.PENDING.value, "assigned_server_id": None, "assigned_at": None,
            })
            if moved:
                await self._events.record(session, job.job_id, job_event.ASSIGN_TIMEOUT, {
                "server_id": job.assigned_server_id, "server_name": names.get(job.assigned_server_id),
                "assigned_at": job.assigned_at})
                count += 1
        if count:
            await session.commit()
        return count

    async def _slots(self, session: AsyncSession, now: datetime) -> list[ServerSlot]:
        running = await self._servers.running_jobs_by_server(session)
        return [
            ServerSlot(
                server_id=s.server_id, name=s.name, active=s.status == ServerStatus.ACTIVE.value,
                online=is_online(s.last_heartbeat_at, now, settings.HEARTBEAT_TIMEOUT_SEC),
                running_jobs=running.get(s.server_id, 0), max_concurrent_jobs=s.max_concurrent_jobs,
                gpu_count=s.gpu_count, last_assigned_at=s.last_assigned_at,
            )
            for s in await self._servers.find_all(session)
        ]

    async def _assign_pending(self, session: AsyncSession, now: datetime) -> int:
        pending = await self._jobs.find_pending(session)
        if not pending:
            return 0
        slots = await self._slots(session, now)
        names = {s.server_id: s.name for s in slots}
        queue = [QueuedJob(job_id=j.job_id, priority=j.priority, created_at=j.created_at,
                           required_gpu=j.required_gpu, pinned_server_id=j.pinned_server_id) for j in pending]
        attempts = {j.job_id: j.attempt for j in pending}
        count = 0
        for plan in plan_assignments(queue, slots, now):
            if not await self._jobs.try_assign(session, plan.job_id, plan.server_id, now):
                continue  # another process took it
            await self._servers.mark_assigned(session, plan.server_id, now)
            details = {"server_id": plan.server_id, "server_name": names.get(plan.server_id),
                       "attempt": attempts.get(plan.job_id)}
            await self._events.record(session, plan.job_id, job_event.ASSIGNED, details)
            await session.commit()
            await self._audit.record(session, act.JOB_ASSIGNED, resource_type=ResourceType.JOB.value,
                                     resource_id=plan.job_id, details=details, actor=SYSTEM)
            count += 1
        return count

    async def status(self, session: AsyncSession, now: datetime | None = None) -> SchedulerStatus:
        now = now or utcnow()
        counts = await self._jobs.count_by_status(session)
        servers = await self._servers.find_all(session)
        online = sum(1 for s in servers if s.status == ServerStatus.ACTIVE.value
                     and is_online(s.last_heartbeat_at, now, settings.HEARTBEAT_TIMEOUT_SEC))
        return SchedulerStatus(
            enabled=settings.ENABLE_SCHEDULER, last_run_at=_state.last_run_at,
            interval_sec=settings.SCHEDULER_INTERVAL_SEC,
            pending=counts.get(JobStatus.PENDING.value, 0), assigned=counts.get(JobStatus.ASSIGNED.value, 0),
            training=counts.get(JobStatus.TRAINING.value, 0), online_servers=online,
        )


async def run_forever(session_factory: async_sessionmaker, interval: timedelta, scheduler: Scheduler | None = None) -> None:
    """Tick every `interval`, forever. Failures are logged, never fatal."""
    scheduler = scheduler or Scheduler()
    while True:
        await asyncio.sleep(interval.total_seconds())
        try:
            async with session_factory() as session:
                report = await scheduler.tick(session)
            if any((report.offline_requeued, report.offline_failed, report.assign_timeouts, report.assigned)):
                logger.info("scheduler tick: %s", report)
        except Exception:
            logger.exception("scheduler tick failed")


def start_scheduler() -> asyncio.Task:
    from app.database import async_session_factory

    return asyncio.create_task(
        run_forever(async_session_factory, timedelta(seconds=settings.SCHEDULER_INTERVAL_SEC))
    )


async def _main() -> None:
    from app.database import async_session_factory, engine

    async with async_session_factory() as session:
        report = await Scheduler().tick(session)
    await engine.dispose()
    print(report)


if __name__ == "__main__":
    asyncio.run(_main())
