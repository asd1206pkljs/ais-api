"""Job state transitions shared by the user, admin, agent and scheduler paths
(design doc 03 §1-2): cancel, finish, retry-or-fail, requeue, with the credit
refund rule, job_events rows, audit records and owner notifications.

Every state change is a conditional UPDATE on the current status, so two
callers racing on the same job cannot both win.
"""
import uuid
from datetime import datetime, timezone

from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.enums import JobStatus, ResourceType, job_event
from app.enums import audit_action as act
from app.enums.job_status import RUNNING_STATUSES
from app.exceptions import ConflictError
from app.models.job import Job
from app.repositories.job_repository import JobRepository
from app.repositories.user_repository import UserRepository
from app.schemas.job import JobCancelResult
from app.services import notifications
from app.services.audit_service import AuditService, audit
from app.services.job_events_service import JobEventsService, job_events
from app.services.scheduler_rules import next_status_after_failure, refund_on_cancel, refund_on_failure

RTYPE = ResourceType.JOB.value
_CANCEL_BEFORE_RUN = [JobStatus.PENDING.value, JobStatus.ASSIGNED.value, JobStatus.PAUSED.value]
_RUNNING = [s.value for s in RUNNING_STATUSES]


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class JobTransitionService:
    def __init__(
        self,
        job_repo: JobRepository | None = None,
        user_repo: UserRepository | None = None,
        events: JobEventsService = job_events,
        audit_svc: AuditService = audit,
        notifier=notifications.notify_job_finished,
    ):
        self._jobs = job_repo or JobRepository()
        self._users = user_repo or UserRepository()
        self._events = events
        self._audit = audit_svc
        self._notify = notifier

    # --- helpers -----------------------------------------------------------------------

    async def _reload(self, session: AsyncSession, job_id: int) -> Job:
        job = await self._jobs.find_by_id(session, job_id)
        if job is None:
            raise ConflictError(f"Job {job_id} disappeared during the transition")
        await session.refresh(job)
        return job

    async def _already_refunded(self, session: AsyncSession, job_id: int) -> bool:
        """A job is refunded at most once: after an admin requeue of a refunded
        job, a second failure or cancellation must not pay out again."""
        events = await self._events.list_for_job(session, job_id)
        return any((e.details or {}).get("refunded") is True for e in events)

    async def _refund(self, session: AsyncSession, job: Job) -> None:
        await self._users.refund_credit(session, job.user_id, 1)

    async def _notify_owner(self, session: AsyncSession, job: Job, status: str, *, refunded: bool) -> None:
        owner = await self._users.find_by_id(session, job.user_id)
        if owner is None:
            return
        self._notify(owner.user_email, job_id=job.job_id, job_name=job.job_name, status=status,
                     error_message=job.error_message, refunded=refunded)

    # --- cancel ------------------------------------------------------------------------

    async def cancel(self, session: AsyncSession, job: Job) -> JobCancelResult:
        """pending/assigned -> cancelled (refund); training -> cancel_requested;
        terminal states are left alone and reported as they are."""
        if job.job_status in _CANCEL_BEFORE_RUN:
            refunded = refund_on_cancel(job.job_status, job.kind) and not await self._already_refunded(session, job.job_id)
            moved = await self._jobs.try_update_if_status(session, job.job_id, _CANCEL_BEFORE_RUN, {
                "job_status": JobStatus.CANCELLED.value, "finished_at": utcnow(),
                "assigned_server_id": None,
            })
            if moved:
                if refunded:
                    await self._refund(session, job)
                await self._events.record(session, job.job_id, job_event.CANCELLED,
                                          {"previous_status": job.job_status, "refunded": refunded})
                await session.commit()
                await self._audit.record(session, act.JOB_CANCELLED, resource_type=RTYPE, resource_id=job.job_id,
                                         details={"previous_status": job.job_status, "refunded": refunded})
                fresh = await self._reload(session, job.job_id)
                await self._notify_owner(session, fresh, JobStatus.CANCELLED.value, refunded=refunded)
                return JobCancelResult(job_status=JobStatus.CANCELLED, cancel_requested=False, refunded=refunded)
            job = await self._reload(session, job.job_id)

        if job.job_status == JobStatus.TRAINING.value:
            if not job.cancel_requested:
                flagged = await self._jobs.try_update_if_status(
                    session, job.job_id, [JobStatus.TRAINING.value], {"cancel_requested": True})
                if flagged:
                    await self._events.record(session, job.job_id, job_event.CANCEL_REQUESTED)
                    await session.commit()
                    await self._audit.record(session, act.JOB_CANCEL_REQUESTED, resource_type=RTYPE,
                                             resource_id=job.job_id)
            return JobCancelResult(job_status=JobStatus.TRAINING, cancel_requested=True, refunded=False)

        return JobCancelResult(job_status=JobStatus(job.job_status), cancel_requested=bool(job.cancel_requested),
                               refunded=False)

    # --- finish (agent) -----------------------------------------------------------------

    async def finish(
        self, session: AsyncSession, job: Job, *, status: str, error_message: str | None, retryable: bool
    ) -> Job:
        if job.job_status not in _RUNNING:
            raise ConflictError(f"Job {job.job_id} is not running (current: {job.job_status})")
        if status == JobStatus.FAILED.value:
            return await self._fail_or_retry(session, job, error=error_message, retryable=retryable,
                                             origin=job_event.FAILED)
        values = {"job_status": status, "finished_at": utcnow(), "error_message": error_message}
        moved = await self._jobs.try_update_if_status(session, job.job_id, _RUNNING, values)
        if not moved:
            raise ConflictError(f"Job {job.job_id} changed state before finish")
        event = job_event.COMPLETED if status == JobStatus.COMPLETE.value else job_event.CANCELLED
        await self._events.record(session, job.job_id, event, {"attempt": job.attempt, "error": error_message})
        await session.commit()
        await self._audit.record(session, act.JOB_FINISHED, resource_type=RTYPE, resource_id=job.job_id,
                                 details={"job_status": status, "attempt": job.attempt})
        fresh = await self._reload(session, job.job_id)
        await self._notify_owner(session, fresh, status, refunded=False)
        return fresh

    async def _fail_or_retry(
        self, session: AsyncSession, job: Job, *, error: str | None, retryable: bool, origin: str
    ) -> Job:
        """Shared by finish(failed) and the scheduler's offline handling."""
        next_status = next_status_after_failure(job.attempt, job.max_attempts) if retryable else JobStatus.FAILED
        if next_status == JobStatus.PENDING:
            values = {
                "job_status": JobStatus.PENDING.value, "attempt": job.attempt + 1, "error_message": error,
                "assigned_server_id": None, "assigned_at": None, "started_at": None, "progress": None,
            }
            event, details = job_event.RETRY_SCHEDULED, {
                "attempt": job.attempt + 1, "max_attempts": job.max_attempts, "error": error, "origin": origin}
            refunded = False
        else:
            values = {"job_status": JobStatus.FAILED.value, "finished_at": utcnow(), "error_message": error}
            event, details = job_event.FAILED, {"attempt": job.attempt, "error": error, "retryable": retryable}
            refunded = (refund_on_failure(job.kind, settings.CREDIT_REFUND_ON_FAILURE)
                        and not await self._already_refunded(session, job.job_id))
        moved = await self._jobs.try_update_if_status(session, job.job_id, _RUNNING, values)
        if not moved:
            raise ConflictError(f"Job {job.job_id} changed state before finish")
        if refunded:
            await self._refund(session, job)
        await self._events.record(session, job.job_id, event, {**details, "refunded": refunded})
        await session.commit()
        await self._audit.record(session, act.JOB_FINISHED, resource_type=RTYPE, resource_id=job.job_id,
                                 details={"job_status": values["job_status"], **details})
        fresh = await self._reload(session, job.job_id)
        if next_status == JobStatus.FAILED:
            await self._notify_owner(session, fresh, JobStatus.FAILED.value, refunded=refunded)
        return fresh

    async def server_offline(
        self, session: AsyncSession, job: Job, server_id: uuid.UUID, server_name: str | None = None
    ) -> Job:
        await self._events.record(session, job.job_id, job_event.SERVER_OFFLINE,
                                  {"server_id": server_id, "server_name": server_name, "attempt": job.attempt})
        return await self._fail_or_retry(session, job, error="training server offline", retryable=True,
                                         origin=job_event.SERVER_OFFLINE)

    # --- admin ---------------------------------------------------------------------------

    async def requeue(self, session: AsyncSession, job: Job) -> Job:
        """failed/cancelled -> pending; attempt kept, no credit charged again."""
        allowed = [JobStatus.FAILED.value, JobStatus.CANCELLED.value]
        moved = await self._jobs.try_update_if_status(session, job.job_id, allowed, {
            "job_status": JobStatus.PENDING.value, "cancel_requested": False, "error_message": None,
            "assigned_server_id": None, "assigned_at": None, "started_at": None, "finished_at": None,
            "progress": None,
        })
        if not moved:
            raise ConflictError(f"Job {job.job_id} cannot be requeued from status {job.job_status}")
        await self._events.record(session, job.job_id, job_event.REQUEUED, {"previous_status": job.job_status})
        await session.commit()
        await self._audit.record(session, act.JOB_REQUEUED, resource_type=RTYPE, resource_id=job.job_id,
                                 details={"previous_status": job.job_status})
        return await self._reload(session, job.job_id)


job_transitions = JobTransitionService()
