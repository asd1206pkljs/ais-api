"""State transitions with refund, event and notification rules (design doc 03 §1-2)."""
import uuid
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config import settings
from app.enums import JobStatus
from app.exceptions import ConflictError
from app.services.job_transition_service import JobTransitionService


def _job(status="pending", kind="train", attempt=1, max_attempts=3, cancel_requested=False):
    job = MagicMock()
    job.job_id = 7
    job.user_id = uuid.uuid4()
    job.job_name = "J"
    job.job_status = status
    job.kind = kind
    job.attempt = attempt
    job.max_attempts = max_attempts
    job.cancel_requested = cancel_requested
    job.error_message = None
    return job


@pytest.fixture
def jobs():
    r = AsyncMock()
    r.try_update_if_status.return_value = True
    return r


@pytest.fixture
def users():
    u = AsyncMock()
    u.find_by_id.return_value = MagicMock(user_email="owner@example.com")
    return u


@pytest.fixture
def events():
    e = AsyncMock()
    e.list_for_job.return_value = []
    return e


@pytest.fixture
def notifier():
    return MagicMock()


@pytest.fixture
def svc(jobs, users, events, notifier):
    return JobTransitionService(jobs, users, events, AsyncMock(), notifier)


@pytest.fixture
def session():
    return AsyncMock()


def _values(jobs):
    return jobs.try_update_if_status.call_args[0][3]


def _events(events):
    return [c[0][2] for c in events.record.call_args_list]


@pytest.mark.asyncio
async def test_cancel_before_execution_refunds_and_notifies(svc, jobs, users, events, notifier, session):
    job = _job("pending")
    jobs.find_by_id.return_value = job
    result = await svc.cancel(session, job)
    assert result.model_dump() == {"job_status": "cancelled", "cancel_requested": False, "refunded": True}
    assert _values(jobs)["job_status"] == "cancelled" and _values(jobs)["assigned_server_id"] is None
    users.refund_credit.assert_awaited_once_with(session, job.user_id, 1)
    assert _events(events) == ["cancelled"]
    notifier.assert_called_once()
    assert notifier.call_args.kwargs["status"] == "cancelled" and notifier.call_args.kwargs["refunded"] is True


@pytest.mark.asyncio
async def test_cancel_assigned_refunds_but_validate_jobs_never_do(svc, jobs, users, session):
    job = _job("assigned")
    jobs.find_by_id.return_value = job
    assert (await svc.cancel(session, job)).refunded is True
    users.refund_credit.reset_mock()
    free = _job("pending", kind="validate")
    jobs.find_by_id.return_value = free
    assert (await svc.cancel(session, free)).refunded is False
    users.refund_credit.assert_not_called()


@pytest.mark.asyncio
async def test_cancel_while_training_only_flags(svc, jobs, users, events, notifier, session):
    job = _job("training")
    jobs.find_by_id.return_value = job
    result = await svc.cancel(session, job)
    assert result.model_dump() == {"job_status": "training", "cancel_requested": True, "refunded": False}
    assert _values(jobs) == {"cancel_requested": True}
    users.refund_credit.assert_not_called()
    assert _events(events) == ["cancel_requested"]
    notifier.assert_not_called()
    # A second request is idempotent: nothing more is written.
    job.cancel_requested = True
    jobs.try_update_if_status.reset_mock()
    assert (await svc.cancel(session, job)).cancel_requested is True
    jobs.try_update_if_status.assert_not_called()


@pytest.mark.asyncio
async def test_cancel_of_finished_job_changes_nothing(svc, jobs, users, session):
    job = _job("complete")
    result = await svc.cancel(session, job)
    assert result.model_dump() == {"job_status": "complete", "cancel_requested": False, "refunded": False}
    jobs.try_update_if_status.assert_not_called()
    users.refund_credit.assert_not_called()


@pytest.mark.asyncio
async def test_cancel_lost_race_falls_through_to_current_state(svc, jobs, session):
    job = _job("pending")
    jobs.try_update_if_status.return_value = False
    reloaded = _job("training")
    jobs.find_by_id.return_value = reloaded
    # The second conditional update (flag cancel) succeeds.
    jobs.try_update_if_status.side_effect = [False, True]
    assert (await svc.cancel(session, job)).cancel_requested is True


@pytest.mark.asyncio
async def test_finish_complete_and_cancelled(svc, jobs, events, notifier, session):
    job = _job("training")
    jobs.find_by_id.return_value = job
    await svc.finish(session, job, status="complete", error_message=None, retryable=True)
    assert _values(jobs)["job_status"] == "complete" and _values(jobs)["finished_at"] is not None
    assert _events(events) == ["completed"] and notifier.call_args.kwargs["status"] == "complete"
    await svc.finish(session, job, status="cancelled", error_message=None, retryable=True)
    assert _values(jobs)["job_status"] == "cancelled" and _events(events)[-1] == "cancelled"
    assert notifier.call_args.kwargs["refunded"] is False


@pytest.mark.asyncio
async def test_finish_failed_retries_while_attempts_remain(svc, jobs, users, events, notifier, session):
    job = _job("training", attempt=1, max_attempts=3)
    jobs.find_by_id.return_value = job
    await svc.finish(session, job, status="failed", error_message="boom", retryable=True)
    values = _values(jobs)
    assert values["job_status"] == "pending" and values["attempt"] == 2 and values["assigned_server_id"] is None
    assert values["error_message"] == "boom"
    assert _events(events) == ["retry_scheduled"]
    users.refund_credit.assert_not_called()
    notifier.assert_not_called()


@pytest.mark.asyncio
async def test_finish_failed_exhausted_refunds_and_notifies(svc, jobs, users, events, notifier, session, monkeypatch):
    job = _job("training", attempt=3, max_attempts=3)
    jobs.find_by_id.return_value = job
    monkeypatch.setattr(settings, "CREDIT_REFUND_ON_FAILURE", True)
    await svc.finish(session, job, status="failed", error_message="boom", retryable=True)
    assert _values(jobs)["job_status"] == "failed"
    users.refund_credit.assert_awaited_once_with(session, job.user_id, 1)
    assert _events(events) == ["failed"]
    assert notifier.call_args.kwargs["status"] == "failed" and notifier.call_args.kwargs["refunded"] is True
    # Refund switched off: no credit movement.
    users.refund_credit.reset_mock()
    monkeypatch.setattr(settings, "CREDIT_REFUND_ON_FAILURE", False)
    await svc.finish(session, job, status="failed", error_message="boom", retryable=True)
    users.refund_credit.assert_not_called()


@pytest.mark.asyncio
async def test_refund_happens_at_most_once_per_job(svc, jobs, users, events, session, monkeypatch):
    """After an admin requeue of an already refunded job, a second failure or
    cancellation must not pay the credit out again."""
    monkeypatch.setattr(settings, "CREDIT_REFUND_ON_FAILURE", True)
    events.list_for_job.return_value = [MagicMock(details={"refunded": True})]
    job = _job("training", attempt=3, max_attempts=3)
    jobs.find_by_id.return_value = job
    await svc.finish(session, job, status="failed", error_message="again", retryable=True)
    users.refund_credit.assert_not_called()
    assert events.record.call_args[0][3]["refunded"] is False
    pending = _job("pending")
    jobs.find_by_id.return_value = pending
    assert (await svc.cancel(session, pending)).refunded is False
    users.refund_credit.assert_not_called()


@pytest.mark.asyncio
async def test_finish_failed_not_retryable_fails_at_once(svc, jobs, events, session):
    job = _job("training", attempt=1, max_attempts=3)
    jobs.find_by_id.return_value = job
    await svc.finish(session, job, status="failed", error_message="bad config", retryable=False)
    assert _values(jobs)["job_status"] == "failed" and _events(events) == ["failed"]


@pytest.mark.asyncio
async def test_finish_requires_running_job(svc, jobs, session):
    with pytest.raises(ConflictError):
        await svc.finish(session, _job("pending"), status="complete", error_message=None, retryable=True)
    jobs.try_update_if_status.return_value = False
    with pytest.raises(ConflictError):
        await svc.finish(session, _job("training"), status="complete", error_message=None, retryable=True)


@pytest.mark.asyncio
async def test_server_offline_records_event_then_retries(svc, jobs, events, session):
    job = _job("training", attempt=2, max_attempts=3)
    jobs.find_by_id.return_value = job
    sid = uuid.uuid4()
    await svc.server_offline(session, job, sid)
    assert _events(events) == ["server_offline", "retry_scheduled"]
    assert _values(jobs)["attempt"] == 3 and _values(jobs)["error_message"] == "training server offline"


@pytest.mark.asyncio
async def test_requeue_only_from_failed_or_cancelled(svc, jobs, events, session):
    job = _job("failed", attempt=3)
    jobs.find_by_id.return_value = job
    await svc.requeue(session, job)
    values = _values(jobs)
    assert values["job_status"] == "pending" and "attempt" not in values and values["cancel_requested"] is False
    assert jobs.try_update_if_status.call_args[0][2] == ["failed", "cancelled"]
    assert _events(events) == ["requeued"]
    jobs.try_update_if_status.return_value = False
    with pytest.raises(ConflictError):
        await svc.requeue(session, _job("pending"))
