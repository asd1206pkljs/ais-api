"""Training-agent API (design doc 03 §5). Authenticated with X-Server-Id /
X-Server-Key; every job endpoint is scoped to the job assigned to that server."""
from fastapi import APIRouter, Depends, Request
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException
from fastapi.responses import Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.dependencies import get_db, require_server
from app.exceptions import ValidationError
from app.middleware import limiter
from app.models.training_server import TrainingServer
from app.schemas.agent import (
    FinishRequest,
    HeartbeatRequest,
    HeartbeatResponse,
    JobAgentRead,
    LogsAppend,
    LogsAppendResponse,
    ProgressResponse,
    ProgressUpdate,
    ResultsUploadResponse,
)
from app.schemas.common import APIResponse
from app.services.agent_service import AgentService

router = APIRouter(prefix="/agent", tags=["agent"])

# Several agents may sit behind one NAT address; limits are per IP.
_RATE = "600/minute"


def _get_service() -> AgentService:
    return AgentService()


_RESULTS_BODY_DOC = {
    "required": True,
    "content": {"multipart/form-data": {"schema": {
        "type": "object", "required": ["file"],
        "properties": {"file": {"type": "string", "format": "binary",
                                "description": "Result bundle (tar.gz); multipart field name `file`"}},
    }}},
}


async def read_bundle_upload(request: Request) -> UploadFile:
    """Multipart field `file`. Declared as no FastAPI body parameter on purpose:
    FastAPI would parse a declared body before `require_server` ran, so the
    upload is only read here, after the server is authenticated (the ASGI
    body-size limit still applies)."""
    try:
        form = await request.form(max_files=1, max_fields=4)
    except MultiPartException as e:
        raise ValidationError(f"Invalid multipart upload: {e}") from e
    upload = form.get("file")
    if not isinstance(upload, UploadFile):
        raise ValidationError("multipart field `file` (tar.gz) is required",
                              errors=[{"field": "file", "message": "tar.gz bundle is required"}])
    return upload


@router.post("/heartbeat", response_model=APIResponse[HeartbeatResponse])
@limiter.limit(_RATE)
async def heartbeat(
    request: Request,
    body: HeartbeatRequest,
    db: AsyncSession = Depends(get_db),
    server: TrainingServer = Depends(require_server),
):
    """Record liveness/resources; returns the jobs assigned to this server and cancel requests."""
    return APIResponse.ok(await _get_service().heartbeat(db, server, body))


@router.get("/jobs/{job_id}", response_model=APIResponse[JobAgentRead])
@limiter.limit(_RATE)
async def get_job(
    request: Request,
    job_id: int,
    db: AsyncSession = Depends(get_db),
    server: TrainingServer = Depends(require_server),
):
    return APIResponse.ok(await _get_service().get_job(db, server, job_id))


@router.get("/jobs/{job_id}/bundle")
@limiter.limit("60/minute")
async def get_job_bundle(
    request: Request,
    job_id: int,
    db: AsyncSession = Depends(get_db),
    server: TrainingServer = Depends(require_server),
):
    """eqp_model tar.gz for the job's simulator (403 unless assigned to this server)."""
    filename, data = await _get_service().bundle(db, server, job_id)
    return Response(
        content=data,
        media_type="application/gzip",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post("/jobs/{job_id}/start", response_model=APIResponse[JobAgentRead])
@limiter.limit(_RATE)
async def start_job(
    request: Request,
    job_id: int,
    db: AsyncSession = Depends(get_db),
    server: TrainingServer = Depends(require_server),
):
    """assigned -> training (409 when the job is not assigned to this server)."""
    return APIResponse.ok(await _get_service().start(db, server, job_id))


@router.post("/jobs/{job_id}/progress", response_model=APIResponse[ProgressResponse])
@limiter.limit(_RATE)
async def report_progress(
    request: Request,
    job_id: int,
    body: ProgressUpdate,
    db: AsyncSession = Depends(get_db),
    server: TrainingServer = Depends(require_server),
):
    return APIResponse.ok(await _get_service().progress(db, server, job_id, body))


@router.post("/jobs/{job_id}/logs", response_model=APIResponse[LogsAppendResponse])
@limiter.limit(_RATE)
async def append_logs(
    request: Request,
    job_id: int,
    body: LogsAppend,
    db: AsyncSession = Depends(get_db),
    server: TrainingServer = Depends(require_server),
):
    """Append up to 500 lines per call to the job's agent.log (size-capped)."""
    appended = await _get_service().append_logs(db, server, job_id, body.lines)
    return APIResponse.ok(LogsAppendResponse(appended=appended))


@router.post("/jobs/{job_id}/results", response_model=APIResponse[ResultsUploadResponse],
             openapi_extra={"requestBody": _RESULTS_BODY_DOC})
@limiter.limit("60/minute")
async def upload_results(
    request: Request,
    job_id: int,
    db: AsyncSession = Depends(get_db),
    server: TrainingServer = Depends(require_server),
):
    """Unpack the result bundle (multipart field `file`, tar.gz) into the job's
    result directory: safe extraction, size-capped, read only after authentication."""
    upload = await read_bundle_upload(request)
    try:
        report = await _get_service().upload_results(db, server, job_id, upload.file)
    finally:
        await upload.close()
    return APIResponse.ok(ResultsUploadResponse(files=report.files, bytes=report.bytes))


@router.post("/jobs/{job_id}/finish", response_model=APIResponse[JobAgentRead])
@limiter.limit(_RATE)
async def finish_job(
    request: Request,
    job_id: int,
    body: FinishRequest,
    db: AsyncSession = Depends(get_db),
    server: TrainingServer = Depends(require_server),
):
    """training -> complete | failed (retry while attempts remain) | cancelled."""
    return APIResponse.ok(await _get_service().finish(db, server, job_id, body))
