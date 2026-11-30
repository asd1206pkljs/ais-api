import uuid
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config import settings
from app.enums import JobStatus
from app.exceptions import AuthorizationError, ConflictError, InsufficientCreditsError, NotFoundError, ValidationError
from app.models.job import Job
from app.schemas.job import JobAdminUpdate, JobCancelResult, JobCreate, JobStatusUpdate, JobUpdate
from app.services.job_service import JobService


def _make_job(user_id=None, status=JobStatus.PENDING.value, kind="train") -> Job:
    job = MagicMock(spec=Job)
    job.job_id = 1
    job.user_id = user_id or uuid.uuid4()
    job.simulator_id = uuid.uuid4()
    job.job_name = "Job"
    job.job_status = status
    job.claimed_by = None
    job.result_path = "/results/1"
    job.kind = kind
    job.priority = 0
    job.train_steps = 100
    job.required_gpu = 0
    job.assigned_server_id = None
    job.pinned_server_id = None
    job.attempt = 1
    job.max_attempts = 3
    job.cancel_requested = False
    job.progress = None
    job.error_message = None
    job.assigned_at = job.started_at = job.finished_at = job.result_uploaded_at = None
    job.created_at = datetime.now(timezone.utc)
    job.updated_at = datetime.now(timezone.utc)
    return job


@pytest.fixture
def repo():
    r = AsyncMock()
    r.count_active_by_user_kind.return_value = 0
    return r


@pytest.fixture
def user_repo():
    u = AsyncMock()
    u.try_deduct_credit.return_value = True
    return u


@pytest.fixture
def storage():
    s = MagicMock()
    s.job_result_dir.return_value = "/results/1"
    return s


@pytest.fixture
def access():
    a = AsyncMock()
    a.is_admin.return_value = False
    a.is_owner = lambda owner, uid: owner == uid
    a.principals.return_value = ["p"]
    a.can_view.return_value = True
    return a


@pytest.fixture
def sharing():
    s = AsyncMock()
    s.access_lists.return_value = {}
    return s


@pytest.fixture
def simulators():
    s = AsyncMock()
    s.find_by_id.return_value = MagicMock(simulator_id=uuid.uuid4(), owner_id=uuid.uuid4(), save_status="complete",
                                          simulator_name="Sim")
    return s


@pytest.fixture
def servers():
    s = AsyncMock()
    s.names_by_ids.return_value = {}
    return s


@pytest.fixture
def events():
    return AsyncMock()


@pytest.fixture
def transitions():
    return AsyncMock()


@pytest.fixture
def service(repo, user_repo, storage, access, sharing, simulators, servers, events, transitions):
    return JobService(repo, user_repo, storage, access, sharing, AsyncMock(), simulators, servers, events, transitions)


@pytest.fixture
def session():
    return AsyncMock()


@pytest.mark.asyncio
async def test_create_requires_simulator_access_and_credit(service, repo, user_repo, access, events, session):
    uid = uuid.uuid4()
    user_repo.find_by_id.return_value = MagicMock()
    access.can_view.return_value = False
    with pytest.raises(AuthorizationError):
        await service.create(session, uid, JobCreate(simulator_id=uuid.uuid4(), job_name="J"))
    user_repo.try_deduct_credit.assert_not_called()

    access.can_view.return_value = True
    user_repo.try_deduct_credit.return_value = False
    with pytest.raises(InsufficientCreditsError):
        await service.create(session, uid, JobCreate(simulator_id=uuid.uuid4(), job_name="J"))
    session.rollback.assert_awaited()

    user_repo.try_deduct_credit.return_value = True
    job = _make_job(uid)
    repo.create.return_value = job
    repo.update.return_value = job
    result = await service.create(session, uid, JobCreate(simulator_id=job.simulator_id, job_name="J", required_gpu=1))
    created = repo.create.call_args[0][1]
    assert result.user_id == uid and "viewers" not in created
    assert created["kind"] == "train" and created["train_steps"] == settings.DEFAULT_TRAIN_STEPS
    assert created["required_gpu"] == 1 and created["max_attempts"] == settings.JOB_MAX_ATTEMPTS
    repo.update.assert_awaited_once_with(session, 1, {"result_path": "/results/1"})
    assert events.record.call_args[0][2] == "created"


@pytest.mark.asyncio
async def test_create_honours_train_steps_and_caps_it():
    assert JobCreate(simulator_id=uuid.uuid4(), job_name="J", train_steps=5).train_steps == 5
    with pytest.raises(ValueError):
        JobCreate(simulator_id=uuid.uuid4(), job_name="J", train_steps=settings.MAX_TRAIN_STEPS + 1)
    with pytest.raises(ValueError):
        JobCreate(simulator_id=uuid.uuid4(), job_name="J", train_steps=0)


@pytest.mark.asyncio
async def test_create_validate_is_free(service, repo, user_repo, simulators, session):
    uid = uuid.uuid4()
    job = _make_job(uid, kind="validate")
    repo.create.return_value = job
    repo.update.return_value = job
    result = await service.create_validate(session, uid, job.simulator_id, None)
    created = repo.create.call_args[0][1]
    assert created["kind"] == "validate" and created["train_steps"] == settings.VALIDATION_MAX_STEPS
    assert created["job_name"] == "validate: Sim" and result.kind == "validate"
    user_repo.try_deduct_credit.assert_not_called()
    await service.create_validate(session, uid, job.simulator_id, 50)
    assert repo.create.call_args[0][1]["train_steps"] == 50


@pytest.mark.asyncio
async def test_results_are_owner_or_viewer_only(service, repo, access, session):
    job = _make_job()
    repo.find_by_id.return_value = job
    access.can_view.return_value = False
    access.is_admin.return_value = True
    assert (await service.get(session, 1, uuid.uuid4())).job_id == 1  # metadata for the console
    with pytest.raises(AuthorizationError):
        await service.get_result_path(session, 1, uuid.uuid4())
    with pytest.raises(AuthorizationError):
        await service.events(session, 1, uuid.uuid4())
    with pytest.raises(AuthorizationError):
        await service.logs(session, 1, uuid.uuid4(), 10)
    access.can_view.return_value = True
    assert await service.get_result_path(session, 1, uuid.uuid4()) == "/results/1"
    repo.find_by_id.return_value = None
    with pytest.raises(NotFoundError):
        await service.get(session, 1, uuid.uuid4())


@pytest.mark.asyncio
async def test_owner_only_operations(service, repo, session):
    job = _make_job()
    repo.find_by_id.return_value = job
    for call in (
        service.update(session, 1, uuid.uuid4(), JobUpdate(job_name="x")),
        service.cancel(session, 1, uuid.uuid4()),
        service.request_cancel(session, 1, uuid.uuid4()),
        service.resume(session, 1, uuid.uuid4()),
        service.delete(session, 1, uuid.uuid4()),
    ):
        with pytest.raises(AuthorizationError):
            await call


@pytest.mark.asyncio
async def test_cancel_delegates_to_transitions_and_alias_matches(service, repo, transitions, session):
    job = _make_job()
    repo.find_by_id.return_value = job
    expected = JobCancelResult(job_status=JobStatus.CANCELLED, cancel_requested=False, refunded=True)
    transitions.cancel.return_value = expected
    assert await service.cancel(session, 1, job.user_id) == expected
    assert await service.request_cancel(session, 1, job.user_id) == expected
    transitions.cancel.assert_awaited_with(session, job)


@pytest.mark.asyncio
async def test_resume_only_reverts_legacy_paused(service, repo, session):
    job = _make_job(status=JobStatus.PAUSED.value)
    repo.find_by_id.return_value = job
    repo.try_transition_status.return_value = True
    assert (await service.resume(session, 1, job.user_id))["resumed"] is True
    repo.try_transition_status.assert_awaited_with(session, 1, JobStatus.PAUSED, JobStatus.PENDING)
    repo.try_transition_status.return_value = False
    job.job_status = JobStatus.CANCELLED.value
    assert await service.resume(session, 1, job.user_id) == {"resumed": False, "current_status": "cancelled"}


@pytest.mark.asyncio
@pytest.mark.parametrize("status,kind,refunded", [
    (JobStatus.PENDING.value, "train", True), (JobStatus.PAUSED.value, "train", True),
    (JobStatus.COMPLETE.value, "train", False),
    (JobStatus.CANCELLED.value, "train", False), (JobStatus.FAILED.value, "train", False),
    (JobStatus.PENDING.value, "validate", False),
])
async def test_delete_refund_rules(service, repo, user_repo, sharing, session, status, kind, refunded):
    job = _make_job(status=status, kind=kind)
    repo.find_by_id.return_value = job
    result = await service.delete(session, 1, job.user_id)
    assert result == {"refunded": refunded, "previous_status": status}
    assert user_repo.refund_credit.await_count == int(refunded)
    sharing.delete_for_resource.assert_awaited_once_with(session, "job", 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [JobStatus.ASSIGNED.value, JobStatus.TRAINING.value])
async def test_delete_refuses_running_jobs(service, repo, sharing, session, status):
    job = _make_job(status=status)
    repo.find_by_id.return_value = job
    with pytest.raises(ConflictError):
        await service.delete(session, 1, job.user_id)
    sharing.delete_for_resource.assert_not_called()


@pytest.mark.asyncio
async def test_create_validate_is_capped_per_user(service, repo, session):
    uid = uuid.uuid4()
    repo.count_active_by_user_kind.return_value = settings.MAX_ACTIVE_VALIDATE_JOBS
    with pytest.raises(ConflictError):
        await service.create_validate(session, uid, uuid.uuid4(), None)
    repo.create.assert_not_called()


@pytest.mark.asyncio
async def test_user_events_hide_server_ids(service, repo, events, session):
    from app.schemas.job import JobEventRead

    job = _make_job()
    repo.find_by_id.return_value = job
    sid = uuid.uuid4()
    events.list_for_job.return_value = [
        JobEventRead(event="assigned", actor_type="system", created_at=job.created_at,
                     details={"server_id": str(sid), "server_name": "gpu-01", "attempt": 1}),
        JobEventRead(event="pinned", actor_type="admin", created_at=job.created_at,
                     details={"old_server_id": None, "new_server_id": str(sid), "new_server_name": "gpu-01"}),
        JobEventRead(event="created", actor_type="user", created_at=job.created_at, details=None),
    ]
    out = await service.events(session, 1, job.user_id)
    assert out[0].details == {"server_name": "gpu-01", "attempt": 1}
    assert out[1].details == {"new_server_name": "gpu-01"} and out[2].details is None
    admin_out = await service.admin_events(session, 1)
    assert admin_out[0].details["server_id"] == str(sid)


@pytest.mark.asyncio
async def test_list_for_user_and_admin_expose_server_name_only(service, repo, access, servers, session):
    uid = uuid.uuid4()
    sid = uuid.uuid4()
    job = _make_job(uid)
    job.assigned_server_id = sid
    repo.find_accessible_by_user.return_value = [job]
    repo.count_accessible_by_user.return_value = 1
    servers.names_by_ids.return_value = {sid: "gpu-01"}
    jobs, meta = await service.list_for_user(session, uid)
    assert len(jobs) == 1 and meta.total == 1 and jobs[0].user_email is None
    assert jobs[0].assigned_server_name == "gpu-01" and "assigned_server_id" not in jobs[0].model_dump()
    servers.names_by_ids.assert_awaited_with(session, [sid])
    access.is_admin.return_value = True
    repo.find_all_newest_with_user.return_value = [(_make_job(), "o@example.com")]
    repo.count.return_value = 1
    jobs, _ = await service.list_for_user(session, uid)
    assert jobs[0].user_email == "o@example.com"


@pytest.mark.asyncio
async def test_internal_claim_and_status(service, repo, session):
    job = _make_job()
    repo.find_by_id.return_value = job
    repo.try_claim.return_value = True
    assert (await service.admin_claim(session, 1, "srv-1")).job_id == 1
    repo.try_claim.return_value = False
    with pytest.raises(ConflictError):
        await service.admin_claim(session, 1, "srv-2")
    repo.update.return_value = job
    await service.admin_set_status(session, 1, JobStatusUpdate(job_status=JobStatus.PENDING))
    assert repo.update.call_args[0][2] == {"job_status": "pending", "claimed_by": None,
                                           "assigned_server_id": None, "assigned_at": None}
    repo.find_by_id_with_user.return_value = (job, "o@example.com")
    read = await service.admin_get(session, 1)
    assert read.result_path == "/results/1" and read.user_email == "o@example.com" and read.kind == "train"


@pytest.mark.asyncio
async def test_admin_patch_records_events_and_checks_server(service, repo, servers, events, session):
    job = _make_job()
    repo.find_by_id.return_value = job
    repo.find_by_id_with_user.return_value = (job, "o@example.com")
    sid = uuid.uuid4()
    servers.find_by_id.return_value = None
    with pytest.raises(ValidationError) as excinfo:
        await service.admin_patch(session, 1, JobAdminUpdate(pinned_server_id=sid))
    assert excinfo.value.errors[0]["field"] == "pinned_server_id"
    repo.update.assert_not_called()

    servers.find_by_id.return_value = MagicMock(server_id=sid)
    servers.names_by_ids.return_value = {sid: "gpu-01"}
    await service.admin_patch(session, 1, JobAdminUpdate(priority=5, pinned_server_id=sid, max_attempts=4))
    pinned = [c for c in events.record.call_args_list if c[0][2] == "pinned"][0][0][3]
    assert pinned["new_server_name"] == "gpu-01" and pinned["new_server_id"] == sid
    assert repo.update.call_args[0][2] == {"priority": 5, "pinned_server_id": sid, "max_attempts": 4}
    assert [c[0][2] for c in events.record.call_args_list] == ["priority_changed", "pinned", "max_attempts_changed"]
    # `pinned_server_id: null` clears the pin; an unchanged value records nothing.
    events.reset_mock()
    repo.update.reset_mock()
    job.pinned_server_id = sid
    await service.admin_patch(session, 1, JobAdminUpdate(pinned_server_id=None))
    assert repo.update.call_args[0][2] == {"pinned_server_id": None}
    with pytest.raises(ValueError):
        JobAdminUpdate()


@pytest.mark.asyncio
async def test_admin_requeue_and_cancel_delegate(service, repo, transitions, session):
    job = _make_job(status=JobStatus.FAILED.value)
    repo.find_by_id.return_value = job
    repo.find_by_id_with_user.return_value = (job, "o@example.com")
    await service.admin_requeue(session, 1)
    transitions.requeue.assert_awaited_once_with(session, job)
    await service.admin_cancel(session, 1)
    transitions.cancel.assert_awaited_once_with(session, job)
