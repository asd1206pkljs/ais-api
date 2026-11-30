"""Payloads of the training-agent API (/agent/*, design doc 03 §5)."""
import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from app.enums import JobKind, JobStatus, ServerStatus
from app.schemas.job import FinishStatus


class HeartbeatResources(BaseModel):
    # Stored verbatim in training_servers.last_resources; extra keys are kept.
    model_config = ConfigDict(extra="allow")

    cpu_util: float | None = Field(None, ge=0, le=100)
    mem_util: float | None = Field(None, ge=0, le=100)
    gpu_util: float | None = Field(None, ge=0, le=100)
    gpu_mem_util: float | None = Field(None, ge=0, le=100)
    disk_free_gb: float | None = Field(None, ge=0)


class HeartbeatCapacity(BaseModel):
    gpu_count: int = Field(0, ge=0)
    cpu_count: int = Field(0, ge=0)
    memory_gb: int = Field(0, ge=0)
    gpu_memory_gb: int = Field(0, ge=0)


class HeartbeatRequest(BaseModel):
    running_job_ids: list[int] = Field(default_factory=list, max_length=256)
    resources: HeartbeatResources | None = None
    agent_version: str | None = Field(None, max_length=64)
    capacity: HeartbeatCapacity | None = None


class ServerBrief(BaseModel):
    server_id: uuid.UUID
    name: str
    max_concurrent_jobs: int
    status: ServerStatus


class JobAgentRead(BaseModel):
    """What an agent needs to run a job. No owner identity, no paths."""

    model_config = ConfigDict(from_attributes=True)

    job_id: int
    kind: JobKind
    job_status: JobStatus
    simulator_id: uuid.UUID
    job_name: str
    train_steps: int | None = None
    attempt: int
    max_attempts: int
    cancel_requested: bool
    hparams_overrides: dict[str, Any] | None = None
    result_uploaded_at: datetime | None = None


class HeartbeatResponse(BaseModel):
    server: ServerBrief
    assigned_jobs: list[JobAgentRead]
    cancel_requested_job_ids: list[int]
    heartbeat_interval_sec: int


class ProgressUpdate(BaseModel):
    step: int = Field(..., ge=0)
    total_steps: int | None = Field(None, ge=0)
    metrics: dict[str, Any] = Field(default_factory=dict)
    message: str | None = Field(None, max_length=2000)


class ProgressResponse(BaseModel):
    cancel_requested: bool


class LogsAppend(BaseModel):
    lines: list[str] = Field(..., max_length=500)


class LogsAppendResponse(BaseModel):
    appended: int


class ResultsUploadResponse(BaseModel):
    files: int
    bytes: int


class FinishRequest(BaseModel):
    status: FinishStatus
    error_message: str | None = Field(None, max_length=4000)
    # failed + retryable: re-queued while attempts remain (design doc 03 §2).
    retryable: bool = True
