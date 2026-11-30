import re

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import FileResponse
from starlette.concurrency import run_in_threadpool
from sqlalchemy.ext.asyncio import AsyncSession

from app.dependencies import get_current_user, get_db, require_internal
from app.enums import JobStatus
from app.middleware import limiter
from app.repositories.job_repository import JobRepository
from app.schemas.common import APIResponse
from app.schemas.job import (
    JobAccessUserRequest,
    JobAdminRead,
    JobCancelResult,
    JobClaimRequest,
    JobCreate,
    JobEventRead,
    JobLogsRead,
    JobMetrics,
    JobRead,
    JobResultFile,
    JobStatusUpdate,
    JobUpdate,
)
from app.schemas.user import UserRead
from app.services import job_result_service
from app.services.job_service import JobService

router = APIRouter(prefix="/jobs", tags=["jobs"])
_repo = JobRepository()
_SAFE_FILENAME = re.compile(r"[^A-Za-z0-9._-]+")


def _get_service() -> JobService:
    return JobService(_repo)


@router.post("", response_model=APIResponse[JobRead])
@limiter.limit("60/minute")
async def create_job(
    request: Request,
    body: JobCreate,
    db: AsyncSession = Depends(get_db),
    current_user: UserRead = Depends(get_current_user),
):
    svc = _get_service()
    job = await svc.create(db, current_user.user_id, body)
    return APIResponse.ok(job)


@router.get("", response_model=APIResponse[list[JobRead]])
@limiter.limit("60/minute")
async def list_jobs(
    request: Request,
    skip: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=500),
    db: AsyncSession = Depends(get_db),
    current_user: UserRead = Depends(get_current_user),
):
    svc = _get_service()
    jobs, meta = await svc.list_for_user(db, current_user.user_id, skip, limit)
    return APIResponse.ok(jobs, meta)


@router.get("/admin/by-status", response_model=APIResponse[list[JobAdminRead]])
@limiter.limit("60/minute")
async def admin_list_by_status(
    request: Request,
    statuses: list[JobStatus] = Query(default=[JobStatus.PENDING]),
    skip: int = Query(0, ge=0),
    limit: int = Query(10, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    _: None = Depends(require_internal),
):
    """Internal-only listing of jobs filtered by status (newest first)."""
    svc = _get_service()
    jobs, meta = await svc.admin_list_by_statuses(db, statuses, skip, limit)
    return APIResponse.ok(jobs, meta)


@router.get("/admin/{job_id}", response_model=APIResponse[JobAdminRead])
@limiter.limit("60/minute")
async def admin_get_job(
    request: Request,
    job_id: int,
    db: AsyncSession = Depends(get_db),
    _: None = Depends(require_internal),
):
    """Internal-only: fetch a single job (with owner email and result_path)."""
    svc = _get_service()
    job = await svc.admin_get(db, job_id)
    return APIResponse.ok(job)


@router.post("/admin/{job_id}/claim", response_model=APIResponse[JobRead])
@limiter.limit("60/minute")
async def admin_claim_job(
    request: Request,
    job_id: int,
    body: JobClaimRequest,
    db: AsyncSession = Depends(get_db),
    _: None = Depends(require_internal),
):
    """Internal-only: atomically claim a pending job (pending→training + claimed_by).

    409 if the job is no longer pending — e.g. another training server claimed it
    first. Launchers must use this instead of PATCH /status to avoid double-claims.
    """
    svc = _get_service()
    job = await svc.admin_claim(db, job_id, body.claimed_by)
    return APIResponse.ok(job)


@router.patch("/admin/{job_id}/status", response_model=APIResponse[JobRead])
@limiter.limit("60/minute")
async def admin_set_status(
    request: Request,
    job_id: int,
    body: JobStatusUpdate,
    db: AsyncSession = Depends(get_db),
    _: None = Depends(require_internal),
):
    """Internal-only direct status update (used by the launcher to mark training/complete/failed)."""
    svc = _get_service()
    job = await svc.admin_set_status(db, job_id, body)
    return APIResponse.ok(job)


@router.get("/{job_id}", response_model=APIResponse[JobRead])
@limiter.limit("60/minute")
async def get_job(
    request: Request,
    job_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: UserRead = Depends(get_current_user),
):
    svc = _get_service()
    job = await svc.get(db, job_id, current_user.user_id)
    return APIResponse.ok(job)


@router.get("/{job_id}/results/summary", response_model=APIResponse[list[dict]])
@limiter.limit("60/minute")
async def get_job_result_summary(
    request: Request,
    job_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: UserRead = Depends(get_current_user),
):
    """Training summary (scatter-plot points) from the job's result_path bundle."""
    result_path = await _get_service().get_result_path(db, job_id, current_user.user_id)
    return APIResponse.ok(job_result_service.get_summary(result_path))


@router.get("/{job_id}/results/episodes", response_model=APIResponse[list[str]])
@limiter.limit("60/minute")
async def list_job_result_episodes(
    request: Request,
    job_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: UserRead = Depends(get_current_user),
):
    """Episode names available in the job's result_path bundle (for gantt)."""
    result_path = await _get_service().get_result_path(db, job_id, current_user.user_id)
    return APIResponse.ok(job_result_service.list_episodes(result_path))


@router.get("/{job_id}/results/gantt-config", response_model=APIResponse[dict])
@limiter.limit("60/minute")
async def get_job_result_gantt_config(
    request: Request,
    job_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: UserRead = Depends(get_current_user),
):
    """exp-web's saved gantt row config from the job's result_path bundle ({} if none)."""
    result_path = await _get_service().get_result_path(db, job_id, current_user.user_id)
    return APIResponse.ok(job_result_service.get_gantt_config(result_path))


@router.get(
    "/{job_id}/results/episodes/{ep_name}/logs",
    response_model=APIResponse[list[dict]],
)
@limiter.limit("60/minute")
async def get_job_result_episode_logs(
    request: Request,
    job_id: int,
    ep_name: str,
    db: AsyncSession = Depends(get_db),
    current_user: UserRead = Depends(get_current_user),
):
    """Gantt bars for one episode from the job's result_path bundle."""
    result_path = await _get_service().get_result_path(db, job_id, current_user.user_id)
    return APIResponse.ok(job_result_service.get_episode_logs(result_path, ep_name))


@router.get("/{job_id}/events", response_model=APIResponse[list[JobEventRead]])
@limiter.limit("60/minute")
async def get_job_events(
    request: Request,
    job_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: UserRead = Depends(get_current_user),
):
    """Lifecycle events (created, assigned, started, ...), newest first."""
    return APIResponse.ok(await _get_service().events(db, job_id, current_user.user_id))


@router.get("/{job_id}/logs", response_model=APIResponse[JobLogsRead])
@limiter.limit("60/minute")
async def get_job_logs(
    request: Request,
    job_id: int,
    tail: int = Query(500, ge=1, le=5000),
    db: AsyncSession = Depends(get_db),
    current_user: UserRead = Depends(get_current_user),
):
    """Last `tail` lines of the agent log."""
    return APIResponse.ok(await _get_service().logs(db, job_id, current_user.user_id, tail))


@router.get("/{job_id}/results/metrics", response_model=APIResponse[JobMetrics])
@limiter.limit("60/minute")
async def get_job_result_metrics(
    request: Request,
    job_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: UserRead = Depends(get_current_user),
):
    """summary.csv digest: row count, last row, best row by reward, columns."""
    result_path = await _get_service().get_result_path(db, job_id, current_user.user_id)
    return APIResponse.ok(await run_in_threadpool(job_result_service.get_metrics, result_path))


@router.get("/{job_id}/results/files", response_model=APIResponse[list[JobResultFile]])
@limiter.limit("60/minute")
async def list_job_result_files(
    request: Request,
    job_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: UserRead = Depends(get_current_user),
):
    result_path = await _get_service().get_result_path(db, job_id, current_user.user_id)
    return APIResponse.ok(await run_in_threadpool(job_result_service.list_files, result_path))


@router.get("/{job_id}/results/model")
@limiter.limit("30/minute")
async def download_job_model(
    request: Request,
    job_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: UserRead = Depends(get_current_user),
):
    """Download the newest checkpoint (.pt) of the job (404 when none)."""
    result_path = await _get_service().get_result_path(db, job_id, current_user.user_id)
    path = await run_in_threadpool(job_result_service.latest_checkpoint, result_path)
    safe_name = _SAFE_FILENAME.sub("_", path.name)[:120] or "model.pt"
    return FileResponse(path, media_type="application/octet-stream", filename=f"job{job_id}-{safe_name}")


@router.get("/{job_id}/results/validation", response_model=APIResponse[dict])
@limiter.limit("60/minute")
async def get_job_validation(
    request: Request,
    job_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: UserRead = Depends(get_current_user),
):
    """validation.json of a kind=validate job."""
    result_path = await _get_service().get_result_path(db, job_id, current_user.user_id)
    return APIResponse.ok(await run_in_threadpool(job_result_service.get_validation, result_path))


@router.put("/{job_id}", response_model=APIResponse[JobRead])
@limiter.limit("60/minute")
async def update_job(
    request: Request,
    job_id: int,
    body: JobUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: UserRead = Depends(get_current_user),
):
    svc = _get_service()
    job = await svc.update(db, job_id, current_user.user_id, body)
    return APIResponse.ok(job)


@router.post("/{job_id}/cancel", response_model=APIResponse[JobCancelResult])
@limiter.limit("60/minute")
async def cancel_job(
    request: Request,
    job_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: UserRead = Depends(get_current_user),
):
    """pending/assigned -> cancelled with refund; training -> cancel requested (no refund)."""
    return APIResponse.ok(await _get_service().cancel(db, job_id, current_user.user_id))


@router.post("/{job_id}/request-cancel", response_model=APIResponse[JobCancelResult])
@limiter.limit("60/minute")
async def request_cancel_job(
    request: Request,
    job_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: UserRead = Depends(get_current_user),
):
    """Legacy alias of POST /jobs/{id}/cancel (same behaviour and payload)."""
    return APIResponse.ok(await _get_service().request_cancel(db, job_id, current_user.user_id))


@router.post("/{job_id}/resume", response_model=APIResponse[dict])
@limiter.limit("60/minute")
async def resume_job(
    request: Request,
    job_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: UserRead = Depends(get_current_user),
):
    svc = _get_service()
    result = await svc.resume(db, job_id, current_user.user_id)
    return APIResponse.ok(result)


@router.delete("/{job_id}", response_model=APIResponse[dict])
@limiter.limit("60/minute")
async def delete_job(
    request: Request,
    job_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: UserRead = Depends(get_current_user),
):
    svc = _get_service()
    result = await svc.delete(db, job_id, current_user.user_id)
    return APIResponse.ok(result)


@router.post("/{job_id}/viewers", response_model=APIResponse[JobRead])
@limiter.limit("60/minute")
async def add_viewer(
    request: Request,
    job_id: int,
    body: JobAccessUserRequest,
    db: AsyncSession = Depends(get_db),
    current_user: UserRead = Depends(get_current_user),
):
    svc = _get_service()
    job = await svc.add_viewer(db, job_id, current_user.user_id, body.user_id)
    return APIResponse.ok(job)


@router.delete("/{job_id}/viewers/{viewer_id}", response_model=APIResponse[JobRead])
@limiter.limit("60/minute")
async def remove_viewer(
    request: Request,
    job_id: int,
    viewer_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: UserRead = Depends(get_current_user),
):
    svc = _get_service()
    job = await svc.remove_viewer(db, job_id, current_user.user_id, viewer_id)
    return APIResponse.ok(job)


