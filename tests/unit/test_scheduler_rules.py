"""Pure scheduling rules (design doc 03 §8): ordering, candidate filtering,
tie-breaks, capacity accounting, retry and refund decisions."""
import uuid
from datetime import datetime, timedelta, timezone

from app.enums import JobStatus
from app.services.scheduler_rules import (
    Assignment,
    QueuedJob,
    ServerSlot,
    choose_server,
    is_online,
    next_status_after_failure,
    order_queue,
    plan_assignments,
    refund_on_cancel,
    refund_on_failure,
)

NOW = datetime(2026, 10, 21, 12, 0, tzinfo=timezone.utc)


def _slot(name="a", **over) -> ServerSlot:
    base = dict(server_id=uuid.uuid4(), name=name, active=True, online=True, running_jobs=0,
                max_concurrent_jobs=1, gpu_count=1, last_assigned_at=None)
    return ServerSlot(**{**base, **over})


def _job(job_id=1, priority=0, age_sec=0, required_gpu=0, pinned=None) -> QueuedJob:
    return QueuedJob(job_id=job_id, priority=priority, created_at=NOW - timedelta(seconds=age_sec),
                     required_gpu=required_gpu, pinned_server_id=pinned)


def test_queue_is_priority_desc_then_fifo():
    jobs = [_job(1, 0, age_sec=10), _job(2, 5, age_sec=1), _job(3, 0, age_sec=20), _job(4, 5, age_sec=2)]
    assert [j.job_id for j in order_queue(jobs)] == [4, 2, 3, 1]


def test_candidates_must_be_active_online_free_and_big_enough():
    assert choose_server(_job(), [_slot(active=False)]) is None
    assert choose_server(_job(), [_slot(online=False)]) is None
    assert choose_server(_job(), [_slot(running_jobs=1, max_concurrent_jobs=1)]) is None
    assert choose_server(_job(required_gpu=2), [_slot(gpu_count=1)]) is None
    ok = _slot(gpu_count=2)
    assert choose_server(_job(required_gpu=2), [ok]) is ok


def test_pinned_job_only_goes_to_its_server():
    a, b = _slot("a"), _slot("b", max_concurrent_jobs=8)
    assert choose_server(_job(pinned=a.server_id), [a, b]) is a
    assert choose_server(_job(pinned=a.server_id), [_slot("a", running_jobs=1), b]) is None
    assert choose_server(_job(pinned=uuid.uuid4()), [a, b]) is None


def test_most_free_capacity_wins_then_oldest_assignment():
    busy = _slot("busy", max_concurrent_jobs=4, running_jobs=3)
    free = _slot("free", max_concurrent_jobs=4, running_jobs=1)
    assert choose_server(_job(), [busy, free]) is free
    recent = _slot("recent", last_assigned_at=NOW)
    older = _slot("older", last_assigned_at=NOW - timedelta(minutes=5))
    never = _slot("never", last_assigned_at=None)
    assert choose_server(_job(), [recent, older]) is older
    assert choose_server(_job(), [recent, older, never]) is never
    # Deterministic last tie-break by name.
    x, y = _slot("y"), _slot("x")
    assert choose_server(_job(), [x, y]).name == "x"


def test_plan_consumes_capacity_and_skips_unplaceable_jobs():
    a = _slot("a", max_concurrent_jobs=1)
    b = _slot("b", max_concurrent_jobs=1, gpu_count=0)
    jobs = [_job(1, priority=1, required_gpu=1), _job(2, required_gpu=1, age_sec=5), _job(3, age_sec=1)]
    plan = plan_assignments(jobs, [a, b], NOW)
    # job 1 (priority) takes the GPU server, job 2 cannot be placed, job 3 gets the CPU server.
    assert plan == [Assignment(1, a.server_id), Assignment(3, b.server_id)]
    # The original slots are untouched (immutable planning).
    assert a.running_jobs == 0 and b.running_jobs == 0


def test_plan_spreads_jobs_across_equal_servers():
    a, b = _slot("a", max_concurrent_jobs=2), _slot("b", max_concurrent_jobs=2)
    plan = plan_assignments([_job(1, age_sec=3), _job(2, age_sec=2), _job(3, age_sec=1)], [a, b], NOW)
    assert [p.server_id for p in plan] == [a.server_id, b.server_id, a.server_id]


def test_online_window():
    assert is_online(None, NOW, 90) is False
    assert is_online(NOW - timedelta(seconds=90), NOW, 90) is True
    assert is_online(NOW - timedelta(seconds=91), NOW, 90) is False


def test_retry_and_refund_rules():
    assert next_status_after_failure(1, 3) == JobStatus.PENDING
    assert next_status_after_failure(3, 3) == JobStatus.FAILED
    assert next_status_after_failure(5, 3) == JobStatus.FAILED
    assert refund_on_cancel("pending", "train") and refund_on_cancel("assigned", "train")
    assert refund_on_cancel("paused", "train")
    assert not refund_on_cancel("training", "train") and not refund_on_cancel("complete", "train")
    assert not refund_on_cancel("pending", "validate")
    assert refund_on_failure("train", True) and not refund_on_failure("train", False)
    assert not refund_on_failure("validate", True)
