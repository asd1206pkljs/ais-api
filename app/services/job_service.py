import uuid

from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from app.config import settings
from app.enums import JobKind, JobStatus, ResourceType, SharePermission, job_event
from app.enums import audit_action as act
from app.exceptions import (
    AuthorizationError,
    ConflictError,
    InsufficientCreditsError,
    NotFoundError,
    ValidationError,
)
from app.models.job import Job
from app.repositories.job_repository import JobRepository
from app.repositories.simulator_repository import SimulatorRepository
from app.repositories.training_server_repository import TrainingServerRepository
from app.repositories.user_repository import UserRepository
from app.schemas.common import PaginationMeta
from app.schemas.job import (
    JobAdminRead,
    JobAdminUpdate,
    JobCancelResult,
    JobCreate,
    JobEventRead,
    JobLogsRead,
    JobRead,
    JobStatusUpdate,
    JobUpdate,
    SimulatorValidationRead,
)
from app.services import job_result_service
from app.services import result_upload_service as uploads
from app.services.access import AccessPolicy, access_policy
from app.services.audit_service import AuditService, audit
from app.services.file_storage_service import FileStorageService, file_storage
from app.services.job_events_service import JobEventsService, job_events
from app.services.job_transition_service import JobTransitionService, job_transitions
from app.services.sharing_service import SharingService

RTYPE = ResourceType.JOB.value
# Deleting a job that never ran gives the credit back (cancelled/failed were refunded already).
_REFUND_ON_DELETE = (JobStatus.PENDING.value, JobStatus.PAUSED.value)
# Event detail keys that identify servers; users only ever see server names.
_SERVER_ID_KEYS = ("server_id",)
_ADMIN_FIELDS = [n for n in JobAdminRead.model_fields if n not in ("user_email", "assigned_server_name")]


def _meta(total: int, skip: int, limit: int) -> PaginationMeta:
    pages = (total + limit - 1) // limit if limit > 0 else 0
    return PaginationMeta(total=total, page=(skip // limit) + 1 if limit else 1, limit=limit, pages=pages)


def redact_event_for_user(event: JobEventRead) -> JobEventRead:
    """Strip server identifiers from event details (names stay)."""
    details = event.details or {}
    kept = {k: v for k, v in details.items() if not k.endswith(_SERVER_ID_KEYS)}
    return event.model_copy(update={"details": kept or None})


def _admin_read(job: Job, user_email: str, server_name: str | None = None) -> JobAdminRead:
    return JobAdminRead.model_validate({
        **{name: getattr(job, name, None) for name in _ADMIN_FIELDS},
        "user_email": user_email,
        "assigned_server_name": server_name,
    })


class JobService:
    def __init__(
        self,
        repo: JobRepository,
        user_repo: UserRepository | None = None,
        storage: FileStorageService = file_storage,
        access: AccessPolicy = access_policy,
        sharing: SharingService | None = None,
        audit_svc: AuditService = audit,
        simulator_repo: SimulatorRepository | None = None,
        server_repo: TrainingServerRepository | None = None,
        events: JobEventsService = job_events,
        transitions: JobTransitionService = job_transitions,
    ):
        self._repo = repo
        self._user_repo = user_repo or UserRepository()
        self._storage = storage
        self._access = access
        self._sharing = sharing or SharingService(access=access, audit_svc=audit_svc)
        self._audit = audit_svc
        self._simulators = simulator_repo or SimulatorRepository()
        self._servers = server_repo or TrainingServerRepository()
        self._events = events
        self._transitions = transitions

    # --- helpers ---------------------------------------------------------------

    async def _load(self, session: AsyncSession, job_id: int) -> Job:
        job = await self._repo.find_by_id(session, job_id)
        if job is None:
            raise NotFoundError("Job", str(job_id))
        return job

    async def _can_view(self, session, job: Job, user_id) -> bool:
        return await self._access.can_view(session, RTYPE, job.job_id, job.user_id, user_id)

    async def _require_view(self, session: AsyncSession, job_id: int, user_id: uuid.UUID) -> Job:
        job = await self._load(session, job_id)
        if not await self._can_view(session, job, user_id):
            raise AuthorizationError()
        return job

    async def _require_owner(self, session: AsyncSession, job_id: int, user_id: uuid.UUID) -> Job:
        job = await self._load(session, job_id)
        if not self._access.is_owner(job.user_id, user_id):
            raise AuthorizationError()
        return job

    async def _server_names(self, session: AsyncSession, rows: list[Job]) -> dict:
        ids = [j.assigned_server_id for j in rows if getattr(j, "assigned_server_id", None)]
        return await self._servers.names_by_ids(session, ids) if ids else {}

    async def _reads(
        self, session: AsyncSession, rows: list[Job], viewer_id: uuid.UUID | None = None,
        emails: dict | None = None,
    ) -> list[JobRead]:
        lists = await self._sharing.access_lists(
            session, RTYPE, [str(j.job_id) for j in rows],
            viewer_id=viewer_id, owners={str(j.job_id): j.user_id for j in rows},
        )
        names = await self._server_names(session, rows)
        out = []
        for j in rows:
            viewers, _ = lists.get(str(j.job_id), ([], []))
            read = JobRead.model_validate(j)
            out.append(read.model_copy(update={
                "viewers": viewers,
                "user_email": (emails or {}).get(j.job_id),
                "assigned_server_name": names.get(getattr(j, "assigned_server_id", None)),
            }))
        return out

    async def _read(self, session: AsyncSession, job: Job, viewer_id: uuid.UUID | None = None) -> JobRead:
        (read,) = await self._reads(session, [job], viewer_id)
        return read

    async def _require_simulator_view(self, session: AsyncSession, simulator_id: uuid.UUID, user_id: uuid.UUID):
        simulator = await self._simulators.find_by_id(session, simulator_id)
        if simulator is None or simulator.save_status == "deleted":
            raise NotFoundError("Simulator", str(simulator_id))
        if not await self._access.can_view(
            session, ResourceType.SIMULATOR.value, simulator.simulator_id, simulator.owner_id, user_id
        ):
            raise AuthorizationError("No access to the selected simulator")
        return simulator

    async def _provision(self, session: AsyncSession, job: Job, user_id: uuid.UUID, details: dict) -> JobRead:
        """Per-job result directory, `created` event and audit row for a new job."""
        result_dir = self._storage.job_result_dir(job.job_id)
        updated = await self._repo.update(session, job.job_id, {"result_path": result_dir})
        await self._events.record(session, job.job_id, job_event.CREATED, details)
        await session.commit()
        await self._audit.record(session, act.JOB_CREATED, resource_type=RTYPE, resource_id=job.job_id,
                                 details=details)
        return await self._read(session, updated or job, user_id)

    # --- user operations ---------------------------------------------------------

    async def create(self, session: AsyncSession, user_id: uuid.UUID, data: JobCreate) -> JobRead:
        user = await self._user_repo.find_by_id(session, user_id)
        if user is None:
            raise NotFoundError("User", str(user_id))
        await self._require_simulator_view(session, data.simulator_id, user_id)

        deducted = await self._user_repo.try_deduct_credit(session, user_id, 1)
        if not deducted:
            await session.rollback()
            raise InsufficientCreditsError()

        train_steps = data.train_steps or settings.DEFAULT_TRAIN_STEPS
        try:
            job = await self._repo.create(session, {
                "user_id": user_id,
                "simulator_id": data.simulator_id,
                "job_name": data.job_name,
                "kind": JobKind.TRAIN.value,
                "train_steps": train_steps,
                "required_gpu": data.required_gpu,
                "max_attempts": settings.JOB_MAX_ATTEMPTS,
            })
        except Exception:
            await session.rollback()
            raise
        return await self._provision(session, job, user_id, {
            "simulator_id": data.simulator_id, "name": data.job_name, "kind": JobKind.TRAIN.value,
            "train_steps": train_steps, "required_gpu": data.required_gpu,
        })

    async def create_validate(
        self, session: AsyncSession, user_id: uuid.UUID, simulator_id: uuid.UUID, steps: int | None
    ) -> JobRead:
        """kind=validate: a short random-policy test run (design doc 03 §10). Free of
        charge, hence capped per user (MAX_ACTIVE_VALIDATE_JOBS queued/running)."""
        simulator = await self._require_simulator_view(session, simulator_id, user_id)
        active = await self._repo.count_active_by_user_kind(session, user_id, JobKind.VALIDATE.value)
        if active >= settings.MAX_ACTIVE_VALIDATE_JOBS:
            raise ConflictError(
                f"You already have {active} validation job(s) queued or running; wait for them to finish")
        train_steps = steps or settings.VALIDATION_MAX_STEPS
        job = await self._repo.create(session, {
            "user_id": user_id,
            "simulator_id": simulator_id,
            "job_name": f"validate: {simulator.simulator_name}"[:255],
            "kind": JobKind.VALIDATE.value,
            "train_steps": train_steps,
            "required_gpu": 0,
            "max_attempts": settings.JOB_MAX_ATTEMPTS,
        })
        return await self._provision(session, job, user_id, {
            "simulator_id": simulator_id, "kind": JobKind.VALIDATE.value, "train_steps": train_steps,
        })

    async def list_for_user(
        self, session: AsyncSession, user_id: uuid.UUID, skip: int = 0, limit: int = 100
    ) -> tuple[list[JobRead], PaginationMeta]:
        if await self._access.is_admin(session, user_id):
            rows = await self._repo.find_all_newest_with_user(session, skip, limit)
            total = await self._repo.count(session)
            jobs = [j for j, _ in rows]
            emails = {j.job_id: email for j, email in rows}
            return await self._reads(session, jobs, user_id, emails), _meta(total, skip, limit)
        principals = await self._access.principals(session, user_id)
        jobs = await self._repo.find_accessible_by_user(session, user_id, principals, skip, limit)
        total = await self._repo.count_accessible_by_user(session, user_id, principals)
        return await self._reads(session, jobs, user_id), _meta(total, skip, limit)

    async def get(self, session: AsyncSession, job_id: int, user_id: uuid.UUID) -> JobRead:
        """Job metadata: owner, viewers, or an admin (admin console)."""
        job = await self._load(session, job_id)
        if not await self._can_view(session, job, user_id) and not await self._access.is_admin(session, user_id):
            raise AuthorizationError()
        return await self._read(session, job, user_id)

    async def get_result_path(self, session: AsyncSession, job_id: int, user_id: uuid.UUID) -> str | None:
        """Result bundle location for the result endpoints. Results are user data,
        so only the owner and people the job was shared with may read them."""
        job = await self._require_view(session, job_id, user_id)
        await self._audit.record(session, act.RESOURCE_READ, resource_type=RTYPE, resource_id=job_id,
                                 details={"part": "results"})
        return job.result_path

    async def events(self, session: AsyncSession, job_id: int, user_id: uuid.UUID) -> list[JobEventRead]:
        await self._require_view(session, job_id, user_id)
        return [redact_event_for_user(e) for e in await self._events.list_for_job(session, job_id)]

    async def logs(self, session: AsyncSession, job_id: int, user_id: uuid.UUID, tail: int) -> JobLogsRead:
        job = await self._require_view(session, job_id, user_id)
        lines, truncated = await run_in_threadpool(uploads.read_log_tail, job.result_path, tail)
        return JobLogsRead(lines=lines, truncated=truncated)

    async def latest_validation(
        self, session: AsyncSession, simulator_id: uuid.UUID, user_id: uuid.UUID
    ) -> SimulatorValidationRead:
        """The caller's most recent validate job on this simulator and its validation.json."""
        await self._require_simulator_view(session, simulator_id, user_id)
        job = await self._repo.find_latest_for_simulator(session, simulator_id, user_id, JobKind.VALIDATE.value)
        if job is None:
            return SimulatorValidationRead()
        try:
            result = job_result_service.get_validation(job.result_path)
        except (NotFoundError, ValidationError):
            result = None
        return SimulatorValidationRead(job=await self._read(session, job, user_id), result=result)

    async def update(self, session: AsyncSession, job_id: int, user_id: uuid.UUID, data: JobUpdate) -> JobRead:
        await self._require_owner(session, job_id, user_id)
        changes = data.model_dump(exclude_none=True)
        updated = await self._repo.update(session, job_id, changes)
        await self._audit.record(session, act.RESOURCE_UPDATED, resource_type=RTYPE, resource_id=job_id,
                                 details=changes)
        return await self._read(session, updated, user_id)

    async def cancel(self, session: AsyncSession, job_id: int, user_id: uuid.UUID) -> JobCancelResult:
        """Design doc 03 §2: before execution -> cancelled (+refund); while
        training -> cancel_requested, the agent finishes it as cancelled."""
        job = await self._require_owner(session, job_id, user_id)
        return await self._transitions.cancel(session, job)

    async def request_cancel(self, session: AsyncSession, job_id: int, user_id: uuid.UUID) -> JobCancelResult:
        """Legacy alias of cancel (same behaviour and payload)."""
        return await self.cancel(session, job_id, user_id)

    async def resume(self, session: AsyncSession, job_id: int, user_id: uuid.UUID) -> dict:
        """Revert a (legacy) user-paused job back to pending."""
        job = await self._require_owner(session, job_id, user_id)

        resumed = await self._repo.try_transition_status(session, job_id, JobStatus.PAUSED, JobStatus.PENDING)
        if resumed:
            await session.commit()
            await self._audit.record(session, act.JOB_RESUMED, resource_type=RTYPE, resource_id=job_id)
            return {"resumed": True, "current_status": JobStatus.PENDING.value}

        await session.refresh(job)
        return {"resumed": False, "current_status": str(job.job_status)}

    async def delete(self, session: AsyncSession, job_id: int, user_id: uuid.UUID) -> dict:
        """Delete a job. Refund 1 credit only if the job never ran (pending /
        assigned / legacy paused) and was not refunded already.

        Returns: {"refunded": bool, "previous_status": str}.
        """
        job = await self._require_owner(session, job_id, user_id)
        if job.job_status in (JobStatus.ASSIGNED.value, JobStatus.TRAINING.value):
            raise ConflictError("Cancel the job before deleting it")

        previous_status = str(job.job_status)
        refundable = previous_status in _REFUND_ON_DELETE and job.kind == JobKind.TRAIN.value
        if refundable:
            await self._user_repo.refund_credit(session, user_id, 1)

        await self._sharing.delete_for_resource(session, RTYPE, job_id)
        await self._repo.delete(session, job_id)
        await self._audit.record(session, act.JOB_DELETED, resource_type=RTYPE, resource_id=job_id,
                                 details={"refunded": refundable, "previous_status": previous_status})
        return {"refunded": refundable, "previous_status": previous_status}

    # --- legacy sharing endpoints ----------------------------------------------------

    async def add_viewer(self, session, job_id: int, owner_id, viewer_id: str) -> JobRead:
        await self._sharing.grant_legacy(session, RTYPE, str(job_id), owner_id, viewer_id, SharePermission.VIEW)
        return await self._read(session, await self._load(session, job_id), owner_id)

    async def remove_viewer(self, session, job_id: int, owner_id, viewer_id: str) -> JobRead:
        await self._sharing.revoke_legacy(session, RTYPE, str(job_id), owner_id, viewer_id, SharePermission.VIEW)
        return await self._read(session, await self._load(session, job_id), owner_id)

    # --- internal (training servers, API key) -------------------------------------------

    async def admin_list_by_statuses(
        self, session: AsyncSession, statuses: list[JobStatus], skip: int = 0, limit: int = 10
    ) -> tuple[list[JobAdminRead], PaginationMeta]:
        rows = await self._repo.find_by_statuses_with_user(session, statuses, skip, limit)
        total = await self._repo.count_by_statuses(session, statuses)
        names = await self._server_names(session, [job for job, _ in rows])
        reads = [_admin_read(job, email, names.get(getattr(job, "assigned_server_id", None))) for job, email in rows]
        return reads, _meta(total, skip, limit)

    async def admin_get(self, session: AsyncSession, job_id: int) -> JobAdminRead:
        row = await self._repo.find_by_id_with_user(session, job_id)
        if row is None:
            raise NotFoundError("Job", str(job_id))
        job, email = row
        names = await self._server_names(session, [job])
        return _admin_read(job, email, names.get(getattr(job, "assigned_server_id", None)))

    async def admin_claim(self, session: AsyncSession, job_id: int, claimed_by: str) -> JobRead:
        """Atomically claim a pending job for a training server (409 if not pending)."""
        job = await self._load(session, job_id)
        claimed = await self._repo.try_claim(session, job_id, claimed_by)
        if not claimed:
            await session.refresh(job)
            raise ConflictError(
                f"Job {job_id} is not pending (current: {job.job_status}, claimed_by: {job.claimed_by})"
            )
        await session.commit()
        await self._audit.record(session, act.JOB_STATUS_CHANGED, resource_type=RTYPE, resource_id=job_id,
                                 details={"job_status": JobStatus.TRAINING.value, "claimed_by": claimed_by})
        return await self._read(session, await self._load(session, job_id))

    async def admin_set_status(self, session: AsyncSession, job_id: int, data: JobStatusUpdate) -> JobRead:
        await self._load(session, job_id)
        values: dict = {"job_status": data.job_status.value}
        if data.job_status == JobStatus.PENDING:
            # 선점 해제: 다른 서버가 다시 잡을 수 있음 (new-flow assignment is released too)
            values.update({"claimed_by": None, "assigned_server_id": None, "assigned_at": None})
        updated = await self._repo.update(session, job_id, values)
        await self._audit.record(session, act.JOB_STATUS_CHANGED, resource_type=RTYPE, resource_id=job_id,
                                 details=values)
        return await self._read(session, updated)

    # --- admin console (design doc 03 §7) ---------------------------------------------------

    async def admin_search(
        self, session: AsyncSession, *, status: str | None, server_id: uuid.UUID | None,
        user_id: uuid.UUID | None, q: str | None, skip: int, limit: int,
    ) -> tuple[list[JobAdminRead], PaginationMeta]:
        rows = await self._repo.search_admin(session, status=status, server_id=server_id, user_id=user_id,
                                             q=q, skip=skip, limit=limit)
        total = await self._repo.count_admin(session, status=status, server_id=server_id, user_id=user_id, q=q)
        return [_admin_read(job, email, name) for job, email, name in rows], _meta(total, skip, limit)

    async def admin_patch(self, session: AsyncSession, job_id: int, data: JobAdminUpdate) -> JobAdminRead:
        job = await self._load(session, job_id)
        changes: dict = {}
        if "priority" in data.model_fields_set and data.priority is not None and data.priority != job.priority:
            changes["priority"] = data.priority
            await self._events.record(session, job_id, job_event.PRIORITY_CHANGED,
                                      {"old": job.priority, "new": data.priority})
        if "pinned_server_id" in data.model_fields_set and data.pinned_server_id != job.pinned_server_id:
            if data.pinned_server_id is not None and await self._servers.find_by_id(session, data.pinned_server_id) is None:
                raise ValidationError("Unknown training server",
                                      errors=[{"field": "pinned_server_id", "message": "training server not found"}])
            changes["pinned_server_id"] = data.pinned_server_id
            names = await self._servers.names_by_ids(
                session, [i for i in (job.pinned_server_id, data.pinned_server_id) if i])
            await self._events.record(session, job_id, job_event.PINNED, {
                "old_server_id": job.pinned_server_id, "new_server_id": data.pinned_server_id,
                "old_server_name": names.get(job.pinned_server_id), "new_server_name": names.get(data.pinned_server_id),
            })
        if "max_attempts" in data.model_fields_set and data.max_attempts is not None and data.max_attempts != job.max_attempts:
            changes["max_attempts"] = data.max_attempts
            await self._events.record(session, job_id, job_event.MAX_ATTEMPTS_CHANGED,
                                      {"old": job.max_attempts, "new": data.max_attempts})
        if changes:
            await self._repo.update(session, job_id, changes)  # commits the events too
            for field, action in (("priority", act.JOB_PRIORITY_CHANGED), ("pinned_server_id", act.JOB_PINNED),
                                  ("max_attempts", act.JOB_MAX_ATTEMPTS_CHANGED)):
                if field in changes:
                    await self._audit.record(session, action, resource_type=RTYPE, resource_id=job_id,
                                             details={field: changes[field]})
        return await self.admin_get(session, job_id)

    async def admin_cancel(self, session: AsyncSession, job_id: int) -> JobCancelResult:
        return await self._transitions.cancel(session, await self._load(session, job_id))

    async def admin_requeue(self, session: AsyncSession, job_id: int) -> JobAdminRead:
        await self._transitions.requeue(session, await self._load(session, job_id))
        return await self.admin_get(session, job_id)

    async def admin_events(self, session: AsyncSession, job_id: int) -> list[JobEventRead]:
        await self._load(session, job_id)
        return await self._events.list_for_job(session, job_id)

    async def admin_logs(self, session: AsyncSession, job_id: int, tail: int) -> JobLogsRead:
        job = await self._load(session, job_id)
        lines, truncated = await run_in_threadpool(uploads.read_log_tail, job.result_path, tail)
        return JobLogsRead(lines=lines, truncated=truncated)
