"""Training-server registry (design doc 03 §3.1, §4, §7): registration with a
one-time API key, heartbeat bookkeeping and agent authentication."""
import uuid
from datetime import datetime, timezone

from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.enums import ServerStatus
from app.enums import audit_action as act
from app.exceptions import AuthenticationError, ConflictError, NotFoundError
from app.models.training_server import TrainingServer
from app.repositories.training_server_repository import TrainingServerRepository
from app.schemas.agent import HeartbeatRequest
from app.schemas.server import ServerAdminRead, ServerCreate, ServerCreated, ServerUpdate
from app.services.audit_service import AuditService, audit
from app.services.scheduler_rules import is_online
from app.services.server_keys import generate_api_key, hash_api_key, verify_api_key

RTYPE = "training_server"


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _parse_uuid(raw: str | None) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(raw)) if raw else None
    except (ValueError, TypeError):
        return None


class ServerService:
    def __init__(self, repo: TrainingServerRepository | None = None, audit_svc: AuditService = audit):
        self._repo = repo or TrainingServerRepository()
        self._audit = audit_svc

    # --- reads ----------------------------------------------------------------------------

    @staticmethod
    def read(server: TrainingServer, running_jobs: int, now: datetime | None = None) -> ServerAdminRead:
        now = now or utcnow()
        return ServerAdminRead(
            server_id=server.server_id, name=server.name, status=server.status,
            gpu_count=server.gpu_count, gpu_memory_gb=server.gpu_memory_gb, cpu_count=server.cpu_count,
            memory_gb=server.memory_gb, max_concurrent_jobs=server.max_concurrent_jobs,
            labels=server.labels or {}, last_heartbeat_at=server.last_heartbeat_at,
            last_resources=server.last_resources, agent_version=server.agent_version,
            online=is_online(server.last_heartbeat_at, now, settings.HEARTBEAT_TIMEOUT_SEC),
            running_jobs=running_jobs, created_at=server.created_at, updated_at=server.updated_at,
        )

    async def _load(self, session: AsyncSession, server_id: uuid.UUID) -> TrainingServer:
        server = await self._repo.find_by_id(session, server_id)
        if server is None:
            raise NotFoundError("TrainingServer", str(server_id))
        return server

    async def _read_one(self, session: AsyncSession, server: TrainingServer) -> ServerAdminRead:
        return self.read(server, await self._repo.count_running_jobs(session, server.server_id))

    async def list(self, session: AsyncSession) -> list[ServerAdminRead]:
        running = await self._repo.running_jobs_by_server(session)
        now = utcnow()
        return [self.read(s, running.get(s.server_id, 0), now) for s in await self._repo.find_all(session)]

    async def get(self, session: AsyncSession, server_id: uuid.UUID) -> ServerAdminRead:
        return await self._read_one(session, await self._load(session, server_id))

    # --- admin writes ----------------------------------------------------------------------

    async def create(self, session: AsyncSession, data: ServerCreate) -> ServerCreated:
        if await self._repo.find_by_name(session, data.name) is not None:
            raise ConflictError(f"A server named '{data.name}' already exists")
        key = generate_api_key()
        server = await self._repo.create(session, {
            **data.model_dump(), "server_id": uuid.uuid4(), "status": ServerStatus.ACTIVE.value,
            "api_key_hash": hash_api_key(key),
        })
        await self._audit.record(session, act.SERVER_CREATED, resource_type=RTYPE, resource_id=server.server_id,
                                 details={"name": server.name})
        return ServerCreated(server=await self._read_one(session, server), api_key=key)

    async def update(self, session: AsyncSession, server_id: uuid.UUID, data: ServerUpdate) -> ServerAdminRead:
        server = await self._load(session, server_id)
        changes = {k: v for k, v in data.model_dump().items() if k in data.model_fields_set}
        if "status" in changes and changes["status"] is not None:
            changes["status"] = ServerStatus(changes["status"]).value
        if changes.get("name") and changes["name"] != server.name:
            if await self._repo.find_by_name(session, changes["name"]) is not None:
                raise ConflictError(f"A server named '{changes['name']}' already exists")
        updated = await self._repo.update(session, server_id, changes)
        await self._audit.record(session, act.SERVER_UPDATED, resource_type=RTYPE, resource_id=server_id,
                                 details=changes)
        return await self._read_one(session, updated or server)

    async def rotate_key(self, session: AsyncSession, server_id: uuid.UUID) -> ServerCreated:
        """The old key stops working immediately; the new one is shown once."""
        server = await self._load(session, server_id)
        key = generate_api_key()
        updated = await self._repo.update(session, server_id, {"api_key_hash": hash_api_key(key)})
        await self._audit.record(session, act.SERVER_KEY_ROTATED, resource_type=RTYPE, resource_id=server_id)
        return ServerCreated(server=await self._read_one(session, updated or server), api_key=key)

    async def delete(self, session: AsyncSession, server_id: uuid.UUID) -> None:
        server = await self._load(session, server_id)
        running = await self._repo.count_running_jobs(session, server_id)
        if running:
            raise ConflictError(f"Server '{server.name}' still has {running} running job(s); disable it instead")
        await self._repo.delete(session, server_id)
        await self._audit.record(session, act.SERVER_DELETED, resource_type=RTYPE, resource_id=server_id,
                                 details={"name": server.name})

    # --- agent side ----------------------------------------------------------------------

    async def authenticate(self, session: AsyncSession, server_id_raw: str | None, key: str | None) -> TrainingServer:
        """X-Server-Id + X-Server-Key -> active server whose sha256(key) matches, else 401."""
        server_id = _parse_uuid(server_id_raw)
        server = await self._repo.find_by_id(session, server_id) if server_id else None
        if server is None or server.status != ServerStatus.ACTIVE.value:
            raise AuthenticationError("Invalid server credentials")
        if not verify_api_key(key, server.api_key_hash):
            raise AuthenticationError("Invalid server credentials")
        return server

    async def heartbeat(self, session: AsyncSession, server: TrainingServer, body: HeartbeatRequest) -> TrainingServer:
        now = utcnow()
        await self._repo.record_heartbeat(
            session, server.server_id, now=now,
            resources=body.resources.model_dump() if body.resources else None,
            agent_version=body.agent_version,
            capacity=body.capacity.model_dump() if body.capacity else None,
        )
        await session.commit()
        fresh = await self._load(session, server.server_id)
        await session.refresh(fresh)  # the UPDATE above bypassed the instance
        return fresh
