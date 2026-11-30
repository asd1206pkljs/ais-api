"""Job queue administration and scheduler status (design doc 03 §7)."""
import uuid

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.dependencies import get_db, require_admin
from app.enums import JobStatus
from app.middleware import limiter
from app.repositories.job_repository import JobRepository
from app.schemas.common import APIResponse
from app.schemas.job import JobAdminRead, JobAdminUpdate, JobCancelResult, JobEventRead, JobLogsRead
from app.schemas.server import SchedulerStatus
from app.schemas.user import UserRead
from app.services.job_service import JobService
from app.services.scheduler_service import Scheduler

router = APIRouter(prefix="/admin", tags=["admin"])
_repo = JobRepository()


def _get_service() -> JobService:
    return JobService(_repo)


@router.get("/jobs", response_model=APIResponse[list[JobAdminRead]])
@limiter.limit("60/minute")
async def list_jobs(
    request: Request,
    status: JobStatus | None = Query(None),
    server_id: uuid.UUID | None = Query(None),
    user_id: uuid.UUID | None = Query(None),
    q: str | None = Query(None, max_length=255, description="job name / owner email contains"),
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
    _: UserRead = Depends(require_admin),
):
    items, meta = await _get_service().admin_search(
        db, status=status.value if status else None, server_id=server_id, user_id=user_id, q=q,
        skip=skip, limit=limit,
    )
    return APIResponse.ok(items, meta)


@router.patch("/jobs/{job_id}", response_model=APIResponse[JobAdminRead])
@limiter.limit("30/minute")
async def update_job(
    request: Request,
    job_id: int,
    body: JobAdminUpdate,
    db: AsyncSession = Depends(get_db),
    _: UserRead = Depends(require_admin),
):
    """Change priority, pin to a server (`pinned_server_id: null` clears) or max_attempts."""
    return APIResponse.ok(await _get_service().admin_patch(db, job_id, body))


@router.post("/jobs/{job_id}/cancel", response_model=APIResponse[JobCancelResult])
@limiter.limit("30/minute")
async def cancel_job(
    request: Request,
    job_id: int,
    db: AsyncSession = Depends(get_db),
    _: UserRead = Depends(require_admin),
):
    """Same rules as the owner's cancel; the audit actor is the administrator."""
    return APIResponse.ok(await _get_service().admin_cancel(db, job_id))


@router.post("/jobs/{job_id}/requeue", response_model=APIResponse[JobAdminRead])
@limiter.limit("30/minute")
async def requeue_job(
    request: Request,
    job_id: int,
    db: AsyncSession = Depends(get_db),
    _: UserRead = Depends(require_admin),
):
    """failed / cancelled -> pending (attempt kept, no new credit charged)."""
    return APIResponse.ok(await _get_service().admin_requeue(db, job_id))


@router.get("/jobs/{job_id}/events", response_model=APIResponse[list[JobEventRead]])
@limiter.limit("60/minute")
async def job_events(
    request: Request,
    job_id: int,
    db: AsyncSession = Depends(get_db),
    _: UserRead = Depends(require_admin),
):
    return APIResponse.ok(await _get_service().admin_events(db, job_id))


@router.get("/jobs/{job_id}/logs", response_model=APIResponse[JobLogsRead])
@limiter.limit("60/minute")
async def job_logs(
    request: Request,
    job_id: int,
    tail: int = Query(500, ge=1, le=5000),
    db: AsyncSession = Depends(get_db),
    _: UserRead = Depends(require_admin),
):
    return APIResponse.ok(await _get_service().admin_logs(db, job_id, tail))


@router.get("/scheduler", response_model=APIResponse[SchedulerStatus])
@limiter.limit("60/minute")
async def scheduler_status(
    request: Request,
    db: AsyncSession = Depends(get_db),
    _: UserRead = Depends(require_admin),
):
    return APIResponse.ok(await Scheduler().status(db))
