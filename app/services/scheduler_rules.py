"""Pure scheduling rules (design doc 03 §8), free of SQLAlchemy so they can be
unit-tested with plain values. `scheduler_service` loads the rows and applies
these decisions with conditional UPDATEs.
"""
import uuid
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Iterable

from app.enums import JobStatus


@dataclass(frozen=True)
class ServerSlot:
    server_id: uuid.UUID
    name: str
    active: bool
    online: bool
    running_jobs: int
    max_concurrent_jobs: int
    gpu_count: int
    last_assigned_at: datetime | None

    @property
    def free_slots(self) -> int:
        return self.max_concurrent_jobs - self.running_jobs


@dataclass(frozen=True)
class QueuedJob:
    job_id: int
    priority: int
    created_at: datetime
    required_gpu: int
    pinned_server_id: uuid.UUID | None


@dataclass(frozen=True)
class Assignment:
    job_id: int
    server_id: uuid.UUID


def is_online(last_heartbeat_at: datetime | None, now: datetime, timeout_sec: int) -> bool:
    """A server is online when its last heartbeat is within timeout_sec of now."""
    if last_heartbeat_at is None:
        return False
    return last_heartbeat_at >= now - timedelta(seconds=timeout_sec)


def order_queue(jobs: Iterable[QueuedJob]) -> list[QueuedJob]:
    """priority desc, then created_at asc (FIFO), then job_id for determinism."""
    return sorted(jobs, key=lambda j: (-j.priority, j.created_at, j.job_id))


def is_eligible(job: QueuedJob, slot: ServerSlot) -> bool:
    if not (slot.active and slot.online):
        return False
    if slot.free_slots <= 0 or slot.gpu_count < job.required_gpu:
        return False
    return job.pinned_server_id is None or slot.server_id == job.pinned_server_id


def _oldest_first(slot: ServerSlot) -> tuple:
    # None (never assigned) sorts before any timestamp; name breaks the last tie.
    never = slot.last_assigned_at is None
    return (0 if never else 1, slot.last_assigned_at or datetime.min, slot.name)


def choose_server(job: QueuedJob, slots: Iterable[ServerSlot]) -> ServerSlot | None:
    """Most free capacity wins; ties go to the server assigned longest ago."""
    candidates = [s for s in slots if is_eligible(job, s)]
    if not candidates:
        return None
    best_free = max(s.free_slots for s in candidates)
    tied = [s for s in candidates if s.free_slots == best_free]
    return min(tied, key=_oldest_first)


def plan_assignments(jobs: Iterable[QueuedJob], slots: Iterable[ServerSlot], now: datetime) -> list[Assignment]:
    """Walk the ordered queue and hand out capacity; a job with no candidate
    stays pending without blocking lower-priority jobs."""
    pool: dict[uuid.UUID, ServerSlot] = {s.server_id: s for s in slots}
    plan: list[Assignment] = []
    for job in order_queue(jobs):
        chosen = choose_server(job, pool.values())
        if chosen is None:
            continue
        plan.append(Assignment(job_id=job.job_id, server_id=chosen.server_id))
        pool[chosen.server_id] = replace(chosen, running_jobs=chosen.running_jobs + 1, last_assigned_at=now)
    return plan


def next_status_after_failure(attempt: int, max_attempts: int) -> JobStatus:
    """Retry while attempts remain (design doc 03 §2): pending(attempt+1) or failed."""
    return JobStatus.PENDING if attempt < max_attempts else JobStatus.FAILED


def refund_on_cancel(status: str, kind: str) -> bool:
    """Cancelling before execution (pending/assigned/legacy paused) refunds the
    credit; running or finished jobs and free validate jobs never do."""
    if kind != "train":
        return False
    return status in (JobStatus.PENDING.value, JobStatus.ASSIGNED.value, JobStatus.PAUSED.value)


def refund_on_failure(kind: str, refund_enabled: bool) -> bool:
    return refund_enabled and kind == "train"
