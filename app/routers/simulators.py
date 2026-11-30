import uuid
from pathlib import Path

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.dependencies import get_current_user, get_db, get_internal_or_user
from app.middleware import limiter
from app.repositories.job_repository import JobRepository
from app.repositories.simulator_repository import SimulatorRepository
from app.schemas.common import APIResponse
from app.schemas.job import JobRead, SimulatorValidationRead, ValidateRequest
from app.schemas.simulator import (
    SimulatorAccessUserRequest,
    SimulatorCreate,
    SimulatorRead,
    SimulatorUpdate,
)
from app.schemas.simulator_config import SimulatorConfig
from app.schemas.user import UserRead
from app.services.job_service import JobService
from app.services.simulator_service import SimulatorService

router = APIRouter(prefix="/simulators", tags=["simulators"])
_repo = SimulatorRepository()


def _get_service() -> SimulatorService:
    return SimulatorService(_repo)


@router.get("", response_model=APIResponse[list[SimulatorRead]])
@limiter.limit("60/minute")
async def list_simulators(
    request: Request,
    skip: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=500),
    db: AsyncSession = Depends(get_db),
    user_id: uuid.UUID = Depends(get_internal_or_user),
):
    svc = _get_service()
    simulators = await svc.list_by_owner(db, user_id, skip, limit)
    return APIResponse.ok(simulators)


@router.post("", response_model=APIResponse[SimulatorRead])
@limiter.limit("60/minute")
async def create_simulator(
    request: Request,
    body: SimulatorCreate,
    db: AsyncSession = Depends(get_db),
    current_user: UserRead = Depends(get_current_user),
):
    svc = _get_service()
    sim = await svc.create(db, current_user.user_id, body)
    return APIResponse.ok(sim)


@router.post("/{simulator_id}/copy", response_model=APIResponse[SimulatorRead])
@limiter.limit("30/minute")
async def copy_simulator(
    request: Request,
    simulator_id: uuid.UUID,
    body: SimulatorCreate,
    db: AsyncSession = Depends(get_db),
    current_user: UserRead = Depends(get_current_user),
):
    svc = _get_service()
    sim = await svc.copy(db, simulator_id, current_user.user_id, body.simulator_name)
    return APIResponse.ok(sim)


@router.get("/{simulator_id}", response_model=APIResponse[SimulatorRead])
@limiter.limit("60/minute")
async def get_simulator(
    request: Request,
    simulator_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: UserRead = Depends(get_current_user),
):
    svc = _get_service()
    sim = await svc.get(db, simulator_id, current_user.user_id)
    return APIResponse.ok(sim)


@router.put("/{simulator_id}", response_model=APIResponse[SimulatorRead])
@limiter.limit("60/minute")
async def update_simulator(
    request: Request,
    simulator_id: uuid.UUID,
    body: SimulatorUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: UserRead = Depends(get_current_user),
):
    svc = _get_service()
    sim = await svc.update(db, simulator_id, current_user.user_id, body)
    return APIResponse.ok(sim)


@router.delete("/{simulator_id}", response_model=APIResponse[None])
@limiter.limit("60/minute")
async def delete_simulator(
    request: Request,
    simulator_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: UserRead = Depends(get_current_user),
):
    svc = _get_service()
    await svc.delete(db, simulator_id, current_user.user_id)
    return APIResponse.ok(None)


@router.post("/{simulator_id}/generate", response_model=APIResponse[dict])
@limiter.limit("10/minute")
async def generate_simulator(
    request: Request,
    simulator_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    user_id: uuid.UUID = Depends(get_internal_or_user),
):
    svc = _get_service()
    output_dir = await svc.generate(db, simulator_id, user_id)
    # Only the model name leaves the server; absolute paths are internal.
    return APIResponse.ok({"eqp_model": Path(output_dir).name})


@router.post("/{simulator_id}/bundle")
@limiter.limit("10/minute")
async def bundle_simulator(
    request: Request,
    simulator_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    user_id: uuid.UUID = Depends(get_internal_or_user),
):
    """eqp_model을 생성해 tar.gz로 응답 (원격 학습 서버용).

    `/generate`는 API 서버 로컬 경로를 반환하므로 같은 호스트에서만 쓸 수 있고,
    분리된 학습 서버는 이 엔드포인트로 번들을 내려받아 로컬에 풀어 사용한다.
    """
    svc = _get_service()
    filename, data = await svc.generate_bundle(db, simulator_id, user_id)
    return Response(
        content=data,
        media_type="application/gzip",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post("/{simulator_id}/validate", response_model=APIResponse[JobRead])
@limiter.limit("10/minute")
async def validate_simulator(
    request: Request,
    simulator_id: uuid.UUID,
    body: ValidateRequest | None = None,
    db: AsyncSession = Depends(get_db),
    current_user: UserRead = Depends(get_current_user),
):
    """Queue a free kind=validate job: a short random-policy test run that
    reports deadlocks and throughput (design doc 03 §10)."""
    steps = body.steps if body else None
    job = await JobService(JobRepository()).create_validate(db, current_user.user_id, simulator_id, steps)
    return APIResponse.ok(job)


@router.get("/{simulator_id}/validation", response_model=APIResponse[SimulatorValidationRead])
@limiter.limit("60/minute")
async def get_simulator_validation(
    request: Request,
    simulator_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: UserRead = Depends(get_current_user),
):
    """The caller's most recent validate job on this simulator and its result."""
    return APIResponse.ok(await JobService(JobRepository()).latest_validation(db, simulator_id, current_user.user_id))


@router.get("/{simulator_id}/config", response_model=APIResponse[SimulatorConfig])
@limiter.limit("60/minute")
async def get_simulator_config(
    request: Request,
    simulator_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: UserRead = Depends(get_current_user),
):
    svc = _get_service()
    config = await svc.get_config(db, simulator_id, current_user.user_id)
    return APIResponse.ok(config)


@router.put("/{simulator_id}/config", response_model=APIResponse[SimulatorConfig])
@limiter.limit("60/minute")
async def update_simulator_config(
    request: Request,
    simulator_id: uuid.UUID,
    body: SimulatorConfig,
    db: AsyncSession = Depends(get_db),
    current_user: UserRead = Depends(get_current_user),
):
    svc = _get_service()
    config = await svc.update_config(db, simulator_id, current_user.user_id, body)
    return APIResponse.ok(config)


@router.post("/{simulator_id}/viewers", response_model=APIResponse[SimulatorRead])
@limiter.limit("60/minute")
async def add_viewer(
    request: Request,
    simulator_id: uuid.UUID,
    body: SimulatorAccessUserRequest,
    db: AsyncSession = Depends(get_db),
    current_user: UserRead = Depends(get_current_user),
):
    svc = _get_service()
    sim = await svc.add_viewer(db, simulator_id, current_user.user_id, body.user_id)
    return APIResponse.ok(sim)


@router.delete("/{simulator_id}/viewers/{viewer_id}", response_model=APIResponse[SimulatorRead])
@limiter.limit("60/minute")
async def remove_viewer(
    request: Request,
    simulator_id: uuid.UUID,
    viewer_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: UserRead = Depends(get_current_user),
):
    svc = _get_service()
    sim = await svc.remove_viewer(db, simulator_id, current_user.user_id, viewer_id)
    return APIResponse.ok(sim)


@router.post("/{simulator_id}/editors", response_model=APIResponse[SimulatorRead])
@limiter.limit("60/minute")
async def add_editor(
    request: Request,
    simulator_id: uuid.UUID,
    body: SimulatorAccessUserRequest,
    db: AsyncSession = Depends(get_db),
    current_user: UserRead = Depends(get_current_user),
):
    svc = _get_service()
    sim = await svc.add_editor(db, simulator_id, current_user.user_id, body.user_id)
    return APIResponse.ok(sim)


@router.delete("/{simulator_id}/editors/{editor_id}", response_model=APIResponse[SimulatorRead])
@limiter.limit("60/minute")
async def remove_editor(
    request: Request,
    simulator_id: uuid.UUID,
    editor_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: UserRead = Depends(get_current_user),
):
    svc = _get_service()
    sim = await svc.remove_editor(db, simulator_id, current_user.user_id, editor_id)
    return APIResponse.ok(sim)
