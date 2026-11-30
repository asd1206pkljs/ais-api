import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.config import settings
from app.enums import JobKind, JobStatus


class JobCreate(BaseModel):
    simulator_id: uuid.UUID
    job_name: str = Field(..., min_length=1, max_length=255)
    # Training stops after this many train steps (settings.DEFAULT_TRAIN_STEPS when omitted).
    train_steps: int | None = Field(None, ge=1)
    # Minimum GPUs the training server must have (0 = CPU is fine).
    required_gpu: int = Field(0, ge=0, le=64)

    @field_validator("train_steps")
    @classmethod
    def _within_limit(cls, v: int | None) -> int | None:
        if v is not None and v > settings.MAX_TRAIN_STEPS:
            raise ValueError(f"train_steps must be at most {settings.MAX_TRAIN_STEPS}")
        return v


class JobRead(BaseModel):
    """Job as seen by its owner / viewers. Exposes the assigned server's *name*
    only: never server ids, keys or filesystem paths."""

    model_config = ConfigDict(from_attributes=True)

    job_id: int
    user_id: uuid.UUID
    # Owner email — populated only for admin listings so admins can identify
    # the owner of each job; None for regular (owner/viewer) listings.
    user_email: str | None = None
    simulator_id: uuid.UUID
    job_name: str
    job_status: JobStatus
    viewers: list[str] = []
    kind: JobKind = JobKind.TRAIN
    priority: int = 0
    train_steps: int | None = None
    required_gpu: int = 0
    attempt: int = 1
    max_attempts: int = 3
    cancel_requested: bool = False
    progress: dict[str, Any] | None = None
    error_message: str | None = None
    assigned_server_name: str | None = None
    assigned_at: datetime | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    result_uploaded_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


class JobUpdate(BaseModel):
    # Status is never set by the owner: only cancel/resume, the scheduler and
    # the training servers move a job between states.
    job_name: str | None = Field(None, min_length=1, max_length=255)


class JobAdminRead(BaseModel):
    """Job listing payload for internal tooling and the admin console — exposes
    the user's email so the operator can identify the owner. `result_path` and
    `claimed_by` are part of the legacy launcher contract."""

    model_config = ConfigDict(from_attributes=True)

    job_id: int
    user_id: uuid.UUID
    user_email: str
    simulator_id: uuid.UUID
    job_name: str
    job_status: JobStatus
    claimed_by: str | None = None
    result_path: str | None = None
    kind: JobKind = JobKind.TRAIN
    priority: int = 0
    train_steps: int | None = None
    required_gpu: int = 0
    attempt: int = 1
    max_attempts: int = 3
    cancel_requested: bool = False
    progress: dict[str, Any] | None = None
    error_message: str | None = None
    assigned_server_id: uuid.UUID | None = None
    assigned_server_name: str | None = None
    pinned_server_id: uuid.UUID | None = None
    assigned_at: datetime | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    result_uploaded_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


class JobAdminUpdate(BaseModel):
    """PATCH /admin/jobs/{id}. `pinned_server_id: null` clears the pin, so the
    field is tracked through model_fields_set rather than its value."""

    priority: int | None = Field(None, ge=-1000, le=1000)
    pinned_server_id: uuid.UUID | None = None
    max_attempts: int | None = Field(None, ge=1, le=20)

    @model_validator(mode="after")
    def _something_to_change(self):
        if not self.model_fields_set:
            raise ValueError("priority, pinned_server_id or max_attempts is required")
        return self


class JobCancelResult(BaseModel):
    job_status: JobStatus
    cancel_requested: bool
    refunded: bool


class JobEventRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    event: str
    actor_type: str
    details: dict[str, Any] | None = None
    created_at: datetime


class JobLogsRead(BaseModel):
    lines: list[str]
    truncated: bool


class JobMetrics(BaseModel):
    rows: int
    last: dict[str, Any] | None = None
    best: dict[str, Any] | None = None
    columns: list[str] = []


class JobResultFile(BaseModel):
    path: str
    bytes: int
    modified_at: datetime


VALIDATE_STEPS_CAP_FACTOR = 10  # a validate run may ask for at most 10x the default budget


class ValidateRequest(BaseModel):
    steps: int | None = Field(None, ge=1)

    @field_validator("steps")
    @classmethod
    def _within_budget(cls, v: int | None) -> int | None:
        cap = settings.VALIDATION_MAX_STEPS * VALIDATE_STEPS_CAP_FACTOR
        if v is not None and v > cap:
            raise ValueError(f"steps must be at most {cap}")
        return v


class SimulatorValidationRead(BaseModel):
    job: JobRead | None = None
    result: dict[str, Any] | None = None


class JobStatusUpdate(BaseModel):
    job_status: JobStatus


class JobClaimRequest(BaseModel):
    claimed_by: str = Field(..., min_length=1, max_length=255,
                            description="Claiming server id (AIS_SERVER_ID or hostname)")


class JobAccessUserRequest(BaseModel):
    user_id: str = Field(..., description="User ID to grant access to")


FinishStatus = Literal["complete", "failed", "cancelled"]
