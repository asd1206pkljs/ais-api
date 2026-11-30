"""Training-server registry payloads (/admin/servers, design doc 03 §7)."""
import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field, model_validator

from app.enums import ServerStatus

_NAME_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._-]{0,254}$"


class ServerCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=255, pattern=_NAME_PATTERN)
    gpu_count: int = Field(0, ge=0, le=1024)
    gpu_memory_gb: int = Field(0, ge=0)
    cpu_count: int = Field(0, ge=0)
    memory_gb: int = Field(0, ge=0)
    max_concurrent_jobs: int = Field(1, ge=1, le=64)
    labels: dict[str, Any] = Field(default_factory=dict)


class ServerUpdate(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=255, pattern=_NAME_PATTERN)
    gpu_count: int | None = Field(None, ge=0, le=1024)
    gpu_memory_gb: int | None = Field(None, ge=0)
    cpu_count: int | None = Field(None, ge=0)
    memory_gb: int | None = Field(None, ge=0)
    max_concurrent_jobs: int | None = Field(None, ge=1, le=64)
    status: ServerStatus | None = None
    labels: dict[str, Any] | None = None

    @model_validator(mode="after")
    def _something_to_change(self):
        if not self.model_fields_set:
            raise ValueError("nothing to update")
        return self


class ServerAdminRead(BaseModel):
    server_id: uuid.UUID
    name: str
    status: ServerStatus
    gpu_count: int
    gpu_memory_gb: int
    cpu_count: int
    memory_gb: int
    max_concurrent_jobs: int
    labels: dict[str, Any]
    last_heartbeat_at: datetime | None
    last_resources: dict[str, Any] | None
    agent_version: str | None
    online: bool
    running_jobs: int
    created_at: datetime
    updated_at: datetime


class ServerCreated(BaseModel):
    """The plaintext key is shown exactly once; only its hash is stored."""

    server: ServerAdminRead
    api_key: str


class SchedulerStatus(BaseModel):
    enabled: bool
    last_run_at: datetime | None
    interval_sec: int
    pending: int
    assigned: int
    training: int
    online_servers: int
