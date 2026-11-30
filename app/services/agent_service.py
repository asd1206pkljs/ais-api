"""Operations behind /agent/* (design doc 03 §5). Every job access is scoped to
the authenticated server: a job assigned elsewhere is a 403."""
from datetime import datetime, timezone
from typing import BinaryIO

from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from app.config import settings
from app.dependencies import _INTERNAL_USER_ID
from app.enums import JobStatus, ResourceType, job_event
from app.enums import audit_action as act
from app.enums.job_status import RUNNING_STATUSES
from app.exceptions import AuthorizationError, ConflictError, NotFoundError
from app.models.job import Job
from app.models.training_server import TrainingServer
from app.repositories.job_repository import JobRepository
from app.repositories.simulator_repository import SimulatorRepository
from app.schemas.agent import (
    FinishRequest,
    HeartbeatRequest,
    HeartbeatResponse,
    JobAgentRead,
    ProgressResponse,
    ProgressUpdate,
    ServerBrief,
)
from app.services import result_upload_service as uploads
from app.services.audit_service import AuditService, audit
from app.services.job_events_service import JobEventsService, job_events
from app.services.job_transition_service import JobTransitionService, job_transitions
from app.services.server_service import ServerService
from app.services.simulator_service import SimulatorService

RTYPE = ResourceType.JOB.value
_RUNNING = [s.value for s in RUNNING_STATUSES]


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def agent_read(job: Job) -> JobAgentRead:
    return JobAgentRead.model_validate(job)


class AgentService:
    def __init__(
        self,
        job_repo: JobRepository | None = None,
        servers: ServerService | None = None,
        transitions: JobTransitionService = job_transitions,
        events: JobEventsService = job_events,
        simulators: SimulatorService | None = None,
        audit_svc: AuditService = audit,
    ):
        self._jobs = job_repo or JobRepository()
        self._servers = servers or ServerService()
        self._transitions = transitions
        self._events = events
        self._simulators = simulators or SimulatorService(SimulatorRepository())
        self._audit = audit_svc

    # --- helpers -----------------------------------------------------------------------

    async def _load_for_server(
        self, session: AsyncSession, server: TrainingServer, job_id: int, statuses: list[str] | None = None
    ) -> Job:
        job = await self._jobs.find_by_id(session, job_id)
        if job is None:
            raise NotFoundError("Job", str(job_id))
        if job.assigned_server_id != server.server_id:
            raise AuthorizationError("Job is not assigned to this server")
        if statuses is not None and job.job_status not in statuses:
            raise ConflictError(f"Job {job_id} is {job.job_status}, expected one of: {', '.join(statuses)}")
        return job

    # --- endpoints -----------------------------------------------------------------------

    async def heartbeat(self, session: AsyncSession, server: TrainingServer, body: HeartbeatRequest) -> HeartbeatResponse:
        server = await self._servers.heartbeat(session, server, body)
        assigned = await self._jobs.find_assigned_to_server(session, server.server_id)
        cancel_ids = await self._jobs.find_cancel_requested_ids(session, server.server_id)
        return HeartbeatResponse(
            server=ServerBrief(server_id=server.server_id, name=server.name,
                               max_concurrent_jobs=server.max_concurrent_jobs, status=server.status),
            assigned_jobs=[agent_read(j) for j in assigned],
            cancel_requested_job_ids=cancel_ids,
            heartbeat_interval_sec=settings.HEARTBEAT_INTERVAL_SEC,
        )

    async def get_job(self, session: AsyncSession, server: TrainingServer, job_id: int) -> JobAgentRead:
        return agent_read(await self._load_for_server(session, server, job_id))

    async def bundle(self, session: AsyncSession, server: TrainingServer, job_id: int) -> tuple[str, bytes]:
        """eqp_model tar.gz for the job's simulator, built as the system principal
        (the server acts for the job owner; it never gets a user's token)."""
        job = await self._load_for_server(session, server, job_id, _RUNNING)
        filename, data = await self._simulators.generate_bundle(session, job.simulator_id, _INTERNAL_USER_ID)
        await self._audit.record(session, act.RESOURCE_READ, resource_type=RTYPE, resource_id=job_id,
                                 details={"part": "bundle", "server": server.name})
        return filename, data

    async def start(self, session: AsyncSession, server: TrainingServer, job_id: int) -> JobAgentRead:
        job = await self._load_for_server(session, server, job_id)
        moved = await self._jobs.try_update_if_status(session, job_id, [JobStatus.ASSIGNED.value], {
            "job_status": JobStatus.TRAINING.value, "started_at": utcnow(), "claimed_by": server.name,
        })
        if not moved:
            raise ConflictError(f"Job {job_id} is not assigned to this server (current: {job.job_status})")
        await self._events.record(session, job_id, job_event.STARTED, {"server_id": server.server_id,
                                                                       "server_name": server.name,
                                                                       "attempt": job.attempt})
        await session.commit()
        await self._audit.record(session, act.JOB_STARTED, resource_type=RTYPE, resource_id=job_id,
                                 details={"server": server.name, "attempt": job.attempt})
        await session.refresh(job)
        return agent_read(job)

    async def progress(self, session: AsyncSession, server: TrainingServer, job_id: int, body: ProgressUpdate) -> ProgressResponse:
        job = await self._load_for_server(session, server, job_id, [JobStatus.TRAINING.value])
        progress = {**body.model_dump(), "updated_at": utcnow().isoformat()}
        await self._jobs.try_update_if_status(session, job_id, [JobStatus.TRAINING.value], {"progress": progress})
        await session.commit()
        await session.refresh(job)
        return ProgressResponse(cancel_requested=bool(job.cancel_requested))

    async def append_logs(self, session: AsyncSession, server: TrainingServer, job_id: int, lines: list[str]) -> int:
        """Accepted while the job is assigned/training; send trailing lines before finish."""
        job = await self._load_for_server(session, server, job_id, _RUNNING)
        return await run_in_threadpool(uploads.append_log_lines, job.result_path, lines)

    async def upload_results(self, session: AsyncSession, server: TrainingServer, job_id: int, stream: BinaryIO) -> uploads.ExtractReport:
        job = await self._load_for_server(session, server, job_id, _RUNNING)
        report = await run_in_threadpool(uploads.extract_bundle, job.result_path, stream)
        await self._jobs.update(session, job_id, {"result_uploaded_at": utcnow()})
        await self._events.record(session, job_id, job_event.RESULTS_UPLOADED,
                                  {"files": report.files, "bytes": report.bytes, "server_name": server.name})
        await session.commit()
        await self._audit.record(session, act.JOB_RESULTS_UPLOADED, resource_type=RTYPE, resource_id=job_id,
                                 details={"files": report.files, "bytes": report.bytes})
        return report

    async def finish(self, session: AsyncSession, server: TrainingServer, job_id: int, body: FinishRequest) -> JobAgentRead:
        job = await self._load_for_server(session, server, job_id)
        fresh = await self._transitions.finish(session, job, status=body.status, error_message=body.error_message,
                                               retryable=body.retryable)
        return agent_read(fresh)

