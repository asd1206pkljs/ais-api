"""Distributed training over HTTP (design doc 03): server registration, agent
heartbeat / start / progress / logs / results / finish, scheduler ticks (called
directly), cancel and retry rules, admin queue controls, validate jobs and the
structured 422 envelope."""
import io
import json
import tarfile
from datetime import timedelta

import pytest
import pytest_asyncio
from sqlalchemy import text

from app.config import settings
from app.services.scheduler_service import Scheduler, utcnow
from tests.conftest import bearer, build_simulator, create_module_set, equipment_config, make_user


@pytest_asyncio.fixture(autouse=True)
async def isolated_queue(db_session):
    """The test database lives for the whole session: neutralise servers and
    unfinished jobs left by earlier tests so tick reports and queue counts
    only reflect this test."""
    await db_session.execute(text(
        "UPDATE jobs SET job_status = 'cancelled' WHERE job_status IN ('pending', 'assigned', 'training')"))
    await db_session.execute(text("UPDATE training_servers SET status = 'disabled'"))
    await db_session.commit()

RESOURCES = {"cpu_util": 12.5, "mem_util": 40.0, "gpu_util": None, "gpu_mem_util": None, "disk_free_gb": 512.0}


def _tar_bytes(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _creds(created: dict) -> dict:
    return {"X-Server-Id": created["server"]["server_id"], "X-Server-Key": created["api_key"]}


async def _register(client, admin, name, **spec) -> dict:
    res = await client.post("/admin/servers", headers=admin, json={"name": name, **spec})
    assert res.status_code == 200, res.text
    return res.json()["data"]


async def _heartbeat(client, creds, **body) -> dict:
    res = await client.post("/agent/heartbeat", headers=creds, json={"running_job_ids": [], "resources": RESOURCES,
                                                                      "agent_version": "0.1", **body})
    assert res.status_code == 200, res.text
    return res.json()["data"]


async def _submit(client, me, sid, **body) -> dict:
    res = await client.post("/jobs", headers=me, json={"simulator_id": sid, "job_name": "J", **body})
    assert res.status_code == 200, res.text
    return res.json()["data"]


async def _credits(client, me) -> int:
    return (await client.get("/users/me", headers=me)).json()["data"]["user_credits"]


async def _job(client, me, jid) -> dict:
    return (await client.get(f"/jobs/{jid}", headers=me)).json()["data"]


async def _events(client, me, jid) -> list[str]:
    return [e["event"] for e in (await client.get(f"/jobs/{jid}/events", headers=me)).json()["data"]]


@pytest.mark.asyncio
async def test_full_training_round_trip(client, db_session, admin_user, other_user):
    user = await make_user(db_session, credits=2)
    me, admin, other = bearer(user), bearer(admin_user), bearer(other_user)
    created = await _register(client, admin, "gpu-01", gpu_count=1, max_concurrent_jobs=1, labels={"site": "lab"})
    creds = _creds(created)
    assert created["api_key"].startswith("ais_srv_") and "api_key_hash" not in created["server"]
    assert (await client.get("/admin/servers", headers=me)).status_code == 403

    # Server authentication: both headers, active server, matching key.
    bad = {**creds, "X-Server-Key": "wrong"}
    assert (await client.post("/agent/heartbeat", headers=bad, json={})).status_code == 401
    assert (await client.post("/agent/heartbeat", headers=me, json={})).status_code == 401
    assert (await client.post("/agent/heartbeat", json={})).status_code == 401
    hb = await _heartbeat(client, creds, capacity={"gpu_count": 4, "cpu_count": 8, "memory_gb": 32})
    assert hb["server"]["name"] == "gpu-01" and hb["assigned_jobs"] == [] and hb["cancel_requested_job_ids"] == []
    assert hb["heartbeat_interval_sec"] == settings.HEARTBEAT_INTERVAL_SEC
    srv = (await client.get(f"/admin/servers/{created['server']['server_id']}", headers=admin)).json()["data"]
    # capacity fills blanks only: the admin's gpu_count stands, cpu/memory came from the agent
    assert srv["online"] is True and srv["running_jobs"] == 0 and srv["gpu_count"] == 1
    assert srv["cpu_count"] == 8 and srv["memory_gb"] == 32 and srv["last_resources"]["disk_free_gb"] == 512.0
    assert srv["agent_version"] == "0.1" and srv["labels"] == {"site": "lab"}

    sid = await build_simulator(client, me)
    job = await _submit(client, me, sid, train_steps=500, required_gpu=1)
    jid = job["job_id"]
    assert job["job_status"] == "pending" and job["train_steps"] == 500 and await _credits(client, me) == 1

    # Scheduler assigns; the user sees the server name only.
    report = await Scheduler().tick(db_session)
    assert report.assigned == 1
    job = await _job(client, me, jid)
    assert job["job_status"] == "assigned" and job["assigned_server_name"] == "gpu-01" and job["assigned_at"]
    assert "assigned_server_id" not in job and "result_path" not in job
    hb = await _heartbeat(client, creds)
    assert [j["job_id"] for j in hb["assigned_jobs"]] == [jid]
    agent_view = hb["assigned_jobs"][0]
    assert agent_view["kind"] == "train" and agent_view["train_steps"] == 500 and agent_view["attempt"] == 1
    assert set(agent_view) == {"job_id", "kind", "job_status", "simulator_id", "job_name", "train_steps", "attempt",
                               "max_attempts", "cancel_requested", "hparams_overrides", "result_uploaded_at"}

    # Another server cannot touch it.
    other_creds = _creds(await _register(client, admin, "gpu-02"))
    assert (await client.get(f"/agent/jobs/{jid}", headers=other_creds)).status_code == 403
    assert (await client.post(f"/agent/jobs/{jid}/start", headers=other_creds)).status_code == 403
    assert (await client.get(f"/agent/jobs/{jid}/bundle", headers=other_creds)).status_code == 403
    assert (await client.get("/agent/jobs/999999", headers=creds)).status_code == 404

    res = await client.get(f"/agent/jobs/{jid}", headers=creds)
    assert res.status_code == 200 and res.json()["data"]["job_status"] == "assigned"
    res = await client.get(f"/agent/jobs/{jid}/bundle", headers=creds)
    assert res.status_code == 200 and res.headers["content-type"] == "application/gzip"
    with tarfile.open(fileobj=io.BytesIO(res.content), mode="r:gz") as tar:
        env = json.load(tar.extractfile("eqp_model/env_config.json"))
    assert env["cluster_type"] == "single_cluster"

    res = await client.post(f"/agent/jobs/{jid}/start", headers=creds)
    assert res.status_code == 200 and res.json()["data"]["job_status"] == "training"
    assert (await client.post(f"/agent/jobs/{jid}/start", headers=creds)).status_code == 409
    assert (await _job(client, me, jid))["started_at"]

    res = await client.post(f"/agent/jobs/{jid}/progress", headers=creds,
                            json={"step": 10, "total_steps": 500, "metrics": {"reward": 1.5}, "message": "warming up"})
    assert res.status_code == 200 and res.json()["data"] == {"cancel_requested": False}
    res = await client.post(f"/agent/jobs/{jid}/logs", headers=creds, json={"lines": ["line one", "line two"]})
    assert res.json()["data"] == {"appended": 2}
    assert (await client.post(f"/agent/jobs/{jid}/logs", headers=creds,
                              json={"lines": ["x"] * 501})).status_code == 422
    job = await _job(client, me, jid)
    assert job["progress"]["step"] == 10 and job["progress"]["metrics"] == {"reward": 1.5} and job["progress"]["updated_at"]
    res = await client.get(f"/jobs/{jid}/logs", headers=me, params={"tail": 1})
    assert res.json()["data"] == {"lines": ["line two"], "truncated": True}
    assert (await client.get(f"/jobs/{jid}/logs", headers=other)).status_code == 403

    # Results upload (multipart field `file`), then the user-facing result views.
    bundle = _tar_bytes({"summary.csv": b"steps,rewards\n1,0.5\n2,0.9\n3,0.7\n", "manifest.json": b"{}",
                         "checkpoints/model_v2.pt": b"PT2", "logs/train.log": b"ok\n"})
    res = await client.post(f"/agent/jobs/{jid}/results", headers=creds,
                            files={"file": ("results.tar.gz", bundle, "application/gzip")})
    assert res.status_code == 200, res.text
    assert res.json()["data"] == {"files": 4, "bytes": sum(len(b) for b in (b"steps,rewards\n1,0.5\n2,0.9\n3,0.7\n", b"{}", b"PT2", b"ok\n"))}
    metrics = (await client.get(f"/jobs/{jid}/results/metrics", headers=me)).json()["data"]
    assert metrics["rows"] == 3 and metrics["best"]["rewards"] == 0.9 and metrics["last"]["steps"] == 3
    assert metrics["columns"] == ["steps", "rewards"]
    files = (await client.get(f"/jobs/{jid}/results/files", headers=me)).json()["data"]
    assert {f["path"] for f in files} >= {"summary.csv", "checkpoints/model_v2.pt", "logs/agent.log"}
    res = await client.get(f"/jobs/{jid}/results/model", headers=me)
    assert res.status_code == 200 and res.content == b"PT2" and "model_v2.pt" in res.headers["content-disposition"]
    assert (await client.get(f"/jobs/{jid}/results/validation", headers=me)).status_code == 404
    assert (await client.get(f"/jobs/{jid}/results/files", headers=other)).status_code == 403
    assert (await client.get(f"/jobs/{jid}/results/files", headers=admin)).status_code == 403
    assert (await _job(client, me, jid))["result_uploaded_at"]

    # The upload is only read after authentication, and it must be a multipart `file` part.
    assert (await client.post(f"/agent/jobs/{jid}/results", headers=bad,
                              files={"file": ("r.tar.gz", bundle, "application/gzip")})).status_code == 401
    res = await client.post(f"/agent/jobs/{jid}/results", headers=creds, files={"other": ("x", b"1")})
    assert res.status_code == 422 and res.json()["errors"] == [{"field": "file", "message": "tar.gz bundle is required"}]
    assert (await client.post(f"/agent/jobs/{jid}/results", headers=creds, json={"file": "x"})).status_code == 422

    res = await client.post(f"/agent/jobs/{jid}/finish", headers=creds, json={"status": "complete"})
    assert res.status_code == 200 and res.json()["data"]["job_status"] == "complete"
    assert (await client.post(f"/agent/jobs/{jid}/finish", headers=creds, json={"status": "complete"})).status_code == 409
    assert (await client.post(f"/agent/jobs/{jid}/logs", headers=creds, json={"lines": ["late"]})).status_code == 409
    job = await _job(client, me, jid)
    assert job["job_status"] == "complete" and job["finished_at"] and job["assigned_server_name"] == "gpu-01"
    assert await _credits(client, me) == 1  # no refund on success
    rows = (await client.get(f"/jobs/{jid}/events", headers=me)).json()["data"]
    events = [e["event"] for e in rows]
    assert events[0] == "completed" and events[-1] == "created"
    assert set(events) == {"created", "assigned", "started", "results_uploaded", "completed"}
    # Users see server names in event details, never server ids.
    assigned = next(e for e in rows if e["event"] == "assigned")
    assert assigned["details"]["server_name"] == "gpu-01" and "server_id" not in assigned["details"]
    assert all("server_id" not in (e["details"] or {}) for e in rows)
    assert (await client.delete(f"/jobs/{jid}", headers=me)).status_code == 200
    srv = (await client.get(f"/admin/servers/{created['server']['server_id']}", headers=admin)).json()["data"]
    assert srv["running_jobs"] == 0

    # Admin console: queue listing with owner email + server name, events and logs; metadata only.
    job2 = await _submit(client, me, sid)
    jid2 = job2["job_id"]
    await Scheduler().tick(db_session)
    assert (await client.post(f"/agent/jobs/{jid2}/start", headers=creds)).status_code == 200
    await client.post(f"/agent/jobs/{jid2}/logs", headers=creds, json={"lines": ["line one", "line two"]})
    res = await client.get("/admin/jobs", headers=admin, params={"status": "training", "q": user.user_email})
    rows = res.json()["data"]
    assert [r["job_id"] for r in rows] == [jid2] and rows[0]["user_email"] == user.user_email
    assert rows[0]["assigned_server_name"] == "gpu-01" and rows[0]["result_path"]
    assert (await client.get("/admin/jobs", headers=admin, params={"server_id": created["server"]["server_id"]})).json()["metadata"]["total"] == 1
    assert (await client.get("/admin/jobs", headers=admin, params={"q": "100%_nomatch"})).json()["data"] == []
    admin_events = (await client.get(f"/admin/jobs/{jid2}/events", headers=admin)).json()["data"]
    assert admin_events[0]["event"] == "started" and admin_events[0]["details"]["server_id"] == created["server"]["server_id"]
    assert (await client.get(f"/admin/jobs/{jid2}/logs", headers=admin)).json()["data"]["lines"] == ["line one", "line two"]
    assert (await client.get("/admin/jobs", headers=me)).status_code == 403
    # A running job cannot be deleted; cancel it first.
    assert (await client.delete(f"/jobs/{jid2}", headers=me)).status_code == 409


@pytest.mark.asyncio
async def test_agent_bodies_are_capped_before_authentication(client, db_session, admin_user):
    from app.middleware import AGENT_JSON_BODY_LIMIT

    creds = _creds(await _register(client, bearer(admin_user), "gpu-07"))
    big = b"{" + b" " * (AGENT_JSON_BODY_LIMIT + 1) + b"}"
    res = await client.post("/agent/heartbeat", headers={**creds, "Content-Type": "application/json"}, content=big)
    assert res.status_code == 413 and res.json()["error"] == "Request body too large"
    # Without credentials the body is refused just the same (nothing is spooled first).
    res = await client.post("/agent/heartbeat", headers={"Content-Type": "application/json"}, content=big)
    assert res.status_code == 413
    # Oversized result bundles are refused before the archive is inspected.
    settings_cap = settings.RESULT_UPLOAD_MAX_MB
    try:
        settings.RESULT_UPLOAD_MAX_MB = 0  # cap = multipart overhead only
        res = await client.post("/agent/jobs/1/results", headers=creds,
                                files={"file": ("r.tar.gz", b"0" * (128 * 1024), "application/gzip")})
        assert res.status_code == 413
    finally:
        settings.RESULT_UPLOAD_MAX_MB = settings_cap
    # Other routes are not touched by the agent limit.
    assert (await client.get("/health")).status_code == 200


@pytest.mark.asyncio
async def test_results_upload_rejects_unsafe_bundles(client, db_session, admin_user):
    user = await make_user(db_session, credits=1)
    me, admin = bearer(user), bearer(admin_user)
    creds = _creds(await _register(client, admin, "gpu-03"))
    await _heartbeat(client, creds)
    sid = await build_simulator(client, me)
    jid = (await _submit(client, me, sid))["job_id"]
    await Scheduler().tick(db_session)
    assert (await client.post(f"/agent/jobs/{jid}/start", headers=creds)).status_code == 200

    for name in ("../evil.txt", "/abs.txt", "ok/../../evil.txt"):
        res = await client.post(f"/agent/jobs/{jid}/results", headers=creds,
                                files={"file": ("r.tar.gz", _tar_bytes({name: b"x"}), "application/gzip")})
        assert res.status_code == 422, name
        assert "Unsafe path" in res.json()["error"]
    res = await client.post(f"/agent/jobs/{jid}/results", headers=creds,
                            files={"file": ("r.tar.gz", b"not a tarball", "application/gzip")})
    assert res.status_code == 422
    assert (await client.get(f"/jobs/{jid}/results/files", headers=me)).json()["data"] == []
    assert (await _job(client, me, jid))["result_uploaded_at"] is None


@pytest.mark.asyncio
async def test_cancel_rules(client, db_session, admin_user, other_user):
    user = await make_user(db_session, credits=3)
    me, admin, other = bearer(user), bearer(admin_user), bearer(other_user)
    creds = _creds(await _register(client, admin, "gpu-04"))
    await _heartbeat(client, creds)
    sid = await build_simulator(client, me)

    # Pending: cancelled at once, credit back; cancelling again changes nothing.
    j1 = (await _submit(client, me, sid))["job_id"]
    assert await _credits(client, me) == 2
    assert (await client.post(f"/jobs/{j1}/cancel", headers=other)).status_code == 403
    res = await client.post(f"/jobs/{j1}/cancel", headers=me)
    assert res.json()["data"] == {"job_status": "cancelled", "cancel_requested": False, "refunded": True}
    assert await _credits(client, me) == 3
    res = await client.post(f"/jobs/{j1}/cancel", headers=me)
    assert res.json()["data"] == {"job_status": "cancelled", "cancel_requested": False, "refunded": False}
    assert await _credits(client, me) == 3

    # Training: only flagged; the agent learns it through heartbeat/progress and finishes as cancelled.
    j2 = (await _submit(client, me, sid))["job_id"]
    await Scheduler().tick(db_session)
    assert (await client.post(f"/agent/jobs/{j2}/start", headers=creds)).status_code == 200
    res = await client.post(f"/jobs/{j2}/cancel", headers=me)
    assert res.json()["data"] == {"job_status": "training", "cancel_requested": True, "refunded": False}
    assert (await _heartbeat(client, creds))["cancel_requested_job_ids"] == [j2]
    res = await client.post(f"/agent/jobs/{j2}/progress", headers=creds, json={"step": 3})
    assert res.json()["data"] == {"cancel_requested": True}
    res = await client.post(f"/agent/jobs/{j2}/finish", headers=creds, json={"status": "cancelled"})
    assert res.json()["data"]["job_status"] == "cancelled"
    assert await _credits(client, me) == 2
    assert (await _events(client, me, j2))[:2] == ["cancelled", "cancel_requested"]

    # Assigned (not started) behaves like pending; an admin may cancel on the owner's behalf.
    j3 = (await _submit(client, me, sid))["job_id"]
    await Scheduler().tick(db_session)
    assert (await _job(client, me, j3))["job_status"] == "assigned"
    res = await client.post(f"/admin/jobs/{j3}/cancel", headers=admin)
    assert res.json()["data"] == {"job_status": "cancelled", "cancel_requested": False, "refunded": True}
    assert await _credits(client, me) == 2
    events = (await client.get(f"/jobs/{j3}/events", headers=me)).json()["data"]
    assert events[0]["event"] == "cancelled" and events[0]["actor_type"] == "admin"
    assert (await _heartbeat(client, creds))["assigned_jobs"] == []


@pytest.mark.asyncio
async def test_offline_requeue_timeouts_and_attempts_exhausted(client, db_session, admin_user, monkeypatch):
    user = await make_user(db_session, credits=1)
    me, admin = bearer(user), bearer(admin_user)
    created = await _register(client, admin, "gpu-05")
    creds = _creds(created)
    await _heartbeat(client, creds)
    sid = await build_simulator(client, me)
    jid = (await _submit(client, me, sid))["job_id"]
    res = await client.patch(f"/admin/jobs/{jid}", headers=admin, json={"max_attempts": 2})
    assert res.status_code == 200 and res.json()["data"]["max_attempts"] == 2

    # Attempt 1 runs, then the server goes silent: the job returns to the queue.
    await Scheduler().tick(db_session)
    assert (await client.post(f"/agent/jobs/{jid}/start", headers=creds)).status_code == 200
    later = utcnow() + timedelta(seconds=settings.SERVER_OFFLINE_REQUEUE_SEC + 5)
    report = await Scheduler().tick(db_session, now=later)
    assert report.offline_requeued == 1 and report.offline_failed == 0 and report.assigned == 0  # server offline
    job = await _job(client, me, jid)
    assert job["job_status"] == "pending" and job["attempt"] == 2 and job["assigned_server_name"] is None
    assert job["error_message"] == "training server offline"
    assert (await _events(client, me, jid))[:2] == ["retry_scheduled", "server_offline"]

    # Assigned but never started: back to pending after ASSIGN_TIMEOUT_SEC (shortened here so
    # the server is still within its heartbeat window at the tick).
    await _heartbeat(client, creds)
    assert (await Scheduler().tick(db_session)).assigned == 1
    monkeypatch.setattr(settings, "ASSIGN_TIMEOUT_SEC", 60)
    report = await Scheduler().tick(db_session, now=utcnow() + timedelta(seconds=65))
    assert report.assign_timeouts == 1 and report.offline_requeued == 0 and report.offline_failed == 0
    # The same tick hands the job out again (the server is online with a free slot); attempt is unchanged.
    assert report.assigned == 1
    job = await _job(client, me, jid)
    assert job["job_status"] == "assigned" and job["attempt"] == 2
    assert (await _events(client, me, jid))[:2] == ["assigned", "assign_timeout"]

    # Attempt 2 fails: attempts exhausted -> failed, credit refunded, owner notified.
    assert (await client.post(f"/agent/jobs/{jid}/start", headers=creds)).status_code == 200
    assert await _credits(client, me) == 0
    res = await client.post(f"/agent/jobs/{jid}/finish", headers=creds,
                            json={"status": "failed", "error_message": "CUDA OOM", "retryable": True})
    assert res.json()["data"]["job_status"] == "failed"
    job = await _job(client, me, jid)
    assert job["job_status"] == "failed" and job["error_message"] == "CUDA OOM" and job["finished_at"]
    assert await _credits(client, me) == 1
    assert (await _events(client, me, jid))[0] == "failed"

    # Admin requeue keeps the attempt counter and charges nothing; a non-retryable failure ends it at once.
    res = await client.post(f"/admin/jobs/{jid}/requeue", headers=admin)
    assert res.json()["data"]["job_status"] == "pending" and res.json()["data"]["attempt"] == 2
    assert await _credits(client, me) == 1
    assert (await client.post(f"/admin/jobs/{jid}/requeue", headers=admin)).status_code == 409
    await Scheduler().tick(db_session)
    assert (await client.post(f"/agent/jobs/{jid}/start", headers=creds)).status_code == 200
    res = await client.post(f"/agent/jobs/{jid}/finish", headers=creds,
                            json={"status": "failed", "error_message": "bad config", "retryable": False})
    assert res.json()["data"]["job_status"] == "failed"
    assert await _credits(client, me) == 1  # refunded once already; never twice for the same job
    # No running jobs remain on the server, so it can be deleted (its key dies with it).
    assert (await client.delete(f"/admin/servers/{created['server']['server_id']}", headers=admin)).status_code == 200
    assert (await client.post("/agent/heartbeat", headers=creds, json={})).status_code == 401


@pytest.mark.asyncio
async def test_admin_priority_pin_and_server_management(client, db_session, admin_user):
    user = await make_user(db_session, credits=3)
    me, admin = bearer(user), bearer(admin_user)
    a = await _register(client, admin, "srv-a")
    b = await _register(client, admin, "srv-b")
    a_id, b_id = a["server"]["server_id"], b["server"]["server_id"]
    await _heartbeat(client, _creds(a))
    await _heartbeat(client, _creds(b))
    assert (await client.post("/admin/servers", headers=admin, json={"name": "srv-a"})).status_code == 409
    assert (await client.post("/admin/servers", headers=admin, json={"name": "bad name!"})).status_code == 422
    sid = await build_simulator(client, me)
    j1 = (await _submit(client, me, sid))["job_id"]
    j2 = (await _submit(client, me, sid))["job_id"]
    j3 = (await _submit(client, me, sid))["job_id"]

    res = await client.patch(f"/admin/jobs/{j3}", headers=admin, json={"priority": 10})
    assert res.json()["data"]["priority"] == 10
    res = await client.patch(f"/admin/jobs/{j2}", headers=admin, json={"pinned_server_id": b_id})
    assert res.json()["data"]["pinned_server_id"] == b_id
    res = await client.patch(f"/admin/jobs/{j2}", headers=admin, json={"pinned_server_id": str(__import__("uuid").uuid4())})
    assert res.status_code == 422 and res.json()["errors"] == [{"field": "pinned_server_id", "message": "training server not found"}]
    assert (await client.patch(f"/admin/jobs/{j2}", headers=admin, json={})).status_code == 422
    assert (await client.patch(f"/admin/jobs/{j2}", headers=me, json={"priority": 1})).status_code == 403
    assert set(await _events(client, me, j2)) == {"created", "pinned"}

    # j3 (priority) is placed first and takes srv-a; j1 then takes srv-b; pinned j2 waits for srv-b.
    report = await Scheduler().tick(db_session)
    assert report.assigned == 2
    assert (await _job(client, me, j3))["assigned_server_name"] == "srv-a"
    assert (await _job(client, me, j1))["assigned_server_name"] == "srv-b"
    assert (await _job(client, me, j2))["job_status"] == "pending"
    status = (await client.get("/admin/scheduler", headers=admin)).json()["data"]
    assert status["pending"] == 1 and status["assigned"] == 2 and status["training"] == 0
    assert status["online_servers"] == 2 and status["last_run_at"] and status["interval_sec"] == settings.SCHEDULER_INTERVAL_SEC
    assert status["enabled"] is False  # tests call tick() directly

    # Unpin and free srv-b: j2 is placed on the next tick.
    res = await client.patch(f"/admin/jobs/{j2}", headers=admin, json={"pinned_server_id": None})
    assert res.json()["data"]["pinned_server_id"] is None
    assert (await client.delete(f"/admin/servers/{b_id}", headers=admin)).status_code == 409  # j1 runs there
    assert (await client.post(f"/admin/jobs/{j1}/cancel", headers=admin)).json()["data"]["job_status"] == "cancelled"
    assert (await Scheduler().tick(db_session)).assigned == 1
    assert (await _job(client, me, j2))["assigned_server_name"] == "srv-b"

    # Disabled servers get nothing; key rotation invalidates the old key immediately.
    res = await client.patch(f"/admin/servers/{a_id}", headers=admin, json={"status": "disabled", "gpu_count": 2})
    assert res.json()["data"]["status"] == "disabled" and res.json()["data"]["gpu_count"] == 2
    assert (await client.post("/agent/heartbeat", headers=_creds(a), json={})).status_code == 401
    res = await client.post(f"/admin/servers/{b_id}/rotate-key", headers=admin)
    new_key = res.json()["data"]["api_key"]
    assert new_key != b["api_key"]
    assert (await client.post("/agent/heartbeat", headers=_creds(b), json={})).status_code == 401
    assert (await client.post("/agent/heartbeat", headers={"X-Server-Id": b_id, "X-Server-Key": new_key},
                              json={})).status_code == 200
    servers = (await client.get("/admin/servers", headers=admin)).json()["data"]
    by_name = {s["name"]: s for s in servers}
    assert by_name["srv-b"]["running_jobs"] == 1 and by_name["srv-a"]["running_jobs"] == 1
    assert (await client.get("/admin/scheduler", headers=admin)).json()["data"]["online_servers"] == 1


@pytest.mark.asyncio
async def test_validate_job_flow(client, db_session, admin_user):
    user = await make_user(db_session, credits=0)
    me, admin = bearer(user), bearer(admin_user)
    creds = _creds(await _register(client, admin, "gpu-06"))
    await _heartbeat(client, creds)
    sid = await build_simulator(client, me)
    assert (await client.get(f"/simulators/{sid}/validation", headers=me)).json()["data"] == {"job": None, "result": None}

    # Free job: no credit needed, no credit taken.
    res = await client.post(f"/simulators/{sid}/validate", headers=me, json={"steps": 100})
    assert res.status_code == 200, res.text
    job = res.json()["data"]
    jid = job["job_id"]
    assert job["kind"] == "validate" and job["train_steps"] == 100 and job["job_status"] == "pending"
    assert await _credits(client, me) == 0
    current = (await client.get(f"/simulators/{sid}/validation", headers=me)).json()["data"]
    assert current["job"]["job_id"] == jid and current["result"] is None

    await Scheduler().tick(db_session)
    hb = await _heartbeat(client, creds)
    assert hb["assigned_jobs"][0]["kind"] == "validate" and hb["assigned_jobs"][0]["train_steps"] == 100
    assert (await client.post(f"/agent/jobs/{jid}/start", headers=creds)).status_code == 200
    result = {"ok": True, "deadlock": False, "deadlock_step": None, "steps": 100, "sim_time_sec": 1234.5,
              "wafers_completed": 50, "throughput_wph": 145.9, "errors": [], "warnings": [], "duration_sec": 3.2}
    res = await client.post(f"/agent/jobs/{jid}/results", headers=creds,
                            files={"file": ("r.tar.gz", _tar_bytes({"validation.json": json.dumps(result).encode()}),
                                            "application/gzip")})
    assert res.status_code == 200, res.text
    assert (await client.post(f"/agent/jobs/{jid}/finish", headers=creds, json={"status": "complete"})).status_code == 200
    assert (await client.get(f"/jobs/{jid}/results/validation", headers=me)).json()["data"] == result
    current = (await client.get(f"/simulators/{sid}/validation", headers=me)).json()["data"]
    assert current["job"]["job_status"] == "complete" and current["result"]["throughput_wph"] == 145.9

    # Default step budget; cancelling a free job never refunds; a stranger sees nothing.
    res = await client.post(f"/simulators/{sid}/validate", headers=me)
    assert res.json()["data"]["train_steps"] == settings.VALIDATION_MAX_STEPS
    pending_id = res.json()["data"]["job_id"]
    # Free jobs are bounded: step budget and number of queued/running validate jobs per user.
    res = await client.post(f"/simulators/{sid}/validate", headers=me,
                            json={"steps": settings.VALIDATION_MAX_STEPS * 10 + 1})
    assert res.status_code == 422 and res.json()["errors"][0]["field"] == "steps"
    assert (await client.post(f"/simulators/{sid}/validate", headers=me, json={"steps": 10})).status_code == 200
    assert (await client.post(f"/simulators/{sid}/validate", headers=me, json={"steps": 10})).status_code == 409
    res = await client.post(f"/jobs/{pending_id}/cancel", headers=me)
    assert res.json()["data"] == {"job_status": "cancelled", "cancel_requested": False, "refunded": False}
    assert (await client.post(f"/simulators/{sid}/validate", headers=me, json={"steps": 10})).status_code == 200
    stranger = bearer(await make_user(db_session))
    assert (await client.post(f"/simulators/{sid}/validate", headers=stranger)).status_code == 403
    assert (await client.get(f"/simulators/{sid}/validation", headers=stranger)).status_code == 403


@pytest.mark.asyncio
async def test_structured_422_for_single_cluster_with_buffer(client, test_user):
    me = bearer(test_user)
    ids = await create_module_set(client, me)
    buf = (await client.post("/modules", headers=me, json={"module_name": "BUF", "module_type": "buffer"})).json()["data"]
    eq = (await client.post("/equipment", headers=me, json={"equipment_name": "Single"})).json()["data"]
    cfg = equipment_config("Single", ids)
    cfg["modules"].append({"module_id": buf["module_id"], "module_type": "buffer", "display_name": "B1",
                           "cluster": ["vacuum_cluster_1", "vacuum_cluster_2"]})
    res = await client.put(f"/equipment/{eq['equipment_id']}/config", headers=me, json=cfg)
    assert res.status_code == 422, res.text
    body = res.json()
    assert body["success"] is False and body["data"] is None and isinstance(body["error"], str)
    assert body["errors"] == [{"field": "modules[5].cluster",
                               "message": "cluster 'vacuum_cluster_2' is not allowed in a single_cluster equipment"}]
    cfg["modules"][5]["cluster"] = ["vacuum_cluster_1"]
    res = await client.put(f"/equipment/{eq['equipment_id']}/config", headers=me, json=cfg)
    assert res.json()["errors"] == [{"field": "modules[5].cluster",
                                     "message": "buffer is not allowed in a single-cluster equipment"}]
    # The stored config is unchanged (still the empty initial one).
    stored = (await client.get(f"/equipment/{eq['equipment_id']}/config", headers=me)).json()["data"]
    assert stored["modules"] == []

    # Request-body validation uses the same envelope and field paths.
    res = await client.post("/jobs", headers=me, json={"simulator_id": str(__import__("uuid").uuid4()),
                                                        "job_name": "J", "train_steps": 0})
    assert res.status_code == 422 and res.json()["errors"][0]["field"] == "train_steps"
    res = await client.post("/equipment", headers=me, json={"equipment_name": "Dual", "cluster_type": "dual_cluster"})
    stored = (await client.get(f"/equipment/{res.json()['data']['equipment_id']}/config", headers=me)).json()["data"]
    assert stored["cluster_type"] == "dual_cluster"
