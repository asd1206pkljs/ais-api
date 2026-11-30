"""Training-server registry for administrators (design doc 03 §7)."""
import uuid

from fastapi import APIRouter, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.dependencies import get_db, require_admin
from app.middleware import limiter
from app.schemas.common import APIResponse
from app.schemas.server import ServerAdminRead, ServerCreate, ServerCreated, ServerUpdate
from app.schemas.user import UserRead
from app.services.server_service import ServerService

router = APIRouter(prefix="/admin/servers", tags=["admin"])


@router.post("", response_model=APIResponse[ServerCreated])
@limiter.limit("30/minute")
async def create_server(
    request: Request,
    body: ServerCreate,
    db: AsyncSession = Depends(get_db),
    _: UserRead = Depends(require_admin),
):
    """Register a training server. The returned `api_key` is shown exactly once."""
    return APIResponse.ok(await ServerService().create(db, body))


@router.get("", response_model=APIResponse[list[ServerAdminRead]])
@limiter.limit("60/minute")
async def list_servers(
    request: Request,
    db: AsyncSession = Depends(get_db),
    _: UserRead = Depends(require_admin),
):
    return APIResponse.ok(await ServerService().list(db))


@router.get("/{server_id}", response_model=APIResponse[ServerAdminRead])
@limiter.limit("60/minute")
async def get_server(
    request: Request,
    server_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    _: UserRead = Depends(require_admin),
):
    return APIResponse.ok(await ServerService().get(db, server_id))


@router.patch("/{server_id}", response_model=APIResponse[ServerAdminRead])
@limiter.limit("30/minute")
async def update_server(
    request: Request,
    server_id: uuid.UUID,
    body: ServerUpdate,
    db: AsyncSession = Depends(get_db),
    _: UserRead = Depends(require_admin),
):
    return APIResponse.ok(await ServerService().update(db, server_id, body))


@router.post("/{server_id}/rotate-key", response_model=APIResponse[ServerCreated])
@limiter.limit("30/minute")
async def rotate_server_key(
    request: Request,
    server_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    _: UserRead = Depends(require_admin),
):
    """Issue a new key (shown once); the previous key stops working immediately."""
    return APIResponse.ok(await ServerService().rotate_key(db, server_id))


@router.delete("/{server_id}", response_model=APIResponse[None])
@limiter.limit("30/minute")
async def delete_server(
    request: Request,
    server_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    _: UserRead = Depends(require_admin),
):
    """409 while the server has assigned/training jobs; prefer status=disabled."""
    await ServerService().delete(db, server_id)
    return APIResponse.ok(None)
