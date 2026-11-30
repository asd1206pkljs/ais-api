import base64
import os
import shutil
import uuid

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost:5432/ais_test")
os.environ.setdefault("JWT_SECRET_KEY", "test-secret-key-for-testing-only")
os.environ.setdefault("FILE_STORAGE_BASE_PATH", "/tmp/ais_test_files")
os.environ.setdefault("TRAIN_RESULTS_BASE_PATH", "/tmp/ais_test_train_results")
os.environ.setdefault("EQP_MODELS_BASE_PATH", "/tmp/ais_test_eqp_models")
os.environ.setdefault("DISABLE_RATE_LIMIT", "true")
# Tests talk to the ASGI app over plain "http", where httpx will not send Secure cookies.
os.environ.setdefault("COOKIE_SECURE", "false")
os.environ.setdefault("ENABLE_BACKGROUND_CLEANUP", "false")
os.environ.setdefault("ENABLE_SCHEDULER", "false")
os.environ.setdefault("EMAIL_BACKEND", "console")
# Multi-user security settings under test.
os.environ.setdefault("DATA_ENCRYPTION_KEY", base64.b64encode(b"\x01" * 32).decode())
os.environ.setdefault("ENCRYPT_DATA_AT_REST", "true")
os.environ.setdefault("CONSENT_REQUIRED", "true")
os.environ.setdefault("TERMS_VERSION", "2026-10-01")
os.environ.setdefault("PRIVACY_VERSION", "2026-10-01")
os.environ.setdefault("SIGNUP_REQUIRE_APPROVAL", "true")
os.environ.setdefault("SIGNUP_AUTO_APPROVE_DOMAINS", "auto.example.com")
os.environ.setdefault("CREDIT_REQUEST_AUTO_APPROVE_MAX", "0")
os.environ.setdefault("CREDIT_PURCHASE_ENABLED", "true")  # exercise the mock checkout path
os.environ.setdefault("ADMIN_EMAILS", "")
os.environ.setdefault("INTERNAL_API_KEY", "test-internal-key")

import app.models  # noqa: E402,F401 - register every table for create_all
from app.database import Base, get_async_session  # noqa: E402
from app.database_ddl import AUDIT_IMMUTABLE_STATEMENTS  # noqa: E402
from app.dependencies import get_db  # noqa: E402
from app.services.auth_service import create_access_token  # noqa: E402

TEST_DB_URL = os.environ["DATABASE_URL"]
CONSENTS = {"terms_version": "2026-10-01", "privacy_version": "2026-10-01"}
PASSWORD = "password123"

# NullPool: pytest-asyncio runs the session-scoped create_tables fixture and
# function-scoped tests on different event loops; an asyncpg connection pooled
# on one loop and reused on another fails with "another operation is in progress".
engine = create_async_engine(TEST_DB_URL, echo=False, poolclass=NullPool)
test_session_factory = async_sessionmaker(engine, expire_on_commit=False)


@pytest_asyncio.fixture(scope="session", autouse=True)
async def create_tables():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
        for statement in AUDIT_IMMUTABLE_STATEMENTS:
            await conn.execute(text(statement))
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
    for path in (os.environ["FILE_STORAGE_BASE_PATH"], os.environ["TRAIN_RESULTS_BASE_PATH"],
                 os.environ["EQP_MODELS_BASE_PATH"]):
        shutil.rmtree(path, ignore_errors=True)


@pytest_asyncio.fixture
async def db_session():
    async with test_session_factory() as session:
        yield session
        await session.rollback()


@pytest_asyncio.fixture
async def client(db_session: AsyncSession):
    from main import app

    async def override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = override_get_db

    # Surface unhandled errors as HTTP 500s (as a real client would see them)
    # instead of re-raising them into the test.
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac

    app.dependency_overrides.clear()


async def make_user(db_session: AsyncSession, *, role: str = "user", status: str = "active",
                    name: str = "Test User", email: str | None = None, credits: int = 0):
    from app.repositories.user_repository import UserRepository
    from app.services.auth_service import hash_password

    return await UserRepository().create(db_session, {
        "user_id": uuid.uuid4(),
        "user_name": name,
        "user_email": email or f"test_{uuid.uuid4().hex[:8]}@example.com",
        "user_password": hash_password(PASSWORD),
        "approved": True,
        "role": role,
        "status": status,
        "user_credits": credits,
    })


def bearer(user) -> dict[str, str]:
    token = create_access_token(user.user_id, user.user_email, user.token_version)
    return {"Authorization": f"Bearer {token}"}


@pytest_asyncio.fixture
async def test_user(db_session: AsyncSession):
    return await make_user(db_session)


@pytest_asyncio.fixture
async def other_user(db_session: AsyncSession):
    return await make_user(db_session, name="Other User")


@pytest_asyncio.fixture
async def admin_user(db_session: AsyncSession):
    return await make_user(db_session, role="admin", name="Admin")


@pytest_asyncio.fixture
async def auth_headers(test_user):
    return bearer(test_user)


@pytest_asyncio.fixture
async def other_headers(other_user):
    return bearer(other_user)


@pytest_asyncio.fixture
async def admin_headers(admin_user):
    return bearer(admin_user)


@pytest_asyncio.fixture
async def authenticated_client(client, auth_headers):
    client.headers.update(auth_headers)
    yield client


# --- equipment / simulator builders shared by integration tests -------------------------
#
# Design doc 02 §2 rejects incomplete layouts on save, so tests build the
# smallest valid single-cluster equipment: loadport + loadlock + process
# module + an EFEM robot + a vacuum robot, with one process and one flow recipe.

MODULE_KEYS = ("lp", "ll", "pm", "r1", "r2")
_MODULE_SPECS = {
    "lp": ("loadport", "LP1", ["efem"]),
    "ll": ("loadlock", "LL1", ["efem", "vacuum_cluster_1"]),
    "pm": ("process_module", "PM1", ["vacuum_cluster_1"]),
    "r1": ("robot", "ATM", ["efem"]),
    "r2": ("robot", "VTM", ["vacuum_cluster_1"]),
}


async def create_module_set(client, headers) -> dict[str, int]:
    """Create the five modules through the API; returns {"lp": id, "ll": id, ...}."""
    ids = {}
    for key in MODULE_KEYS:
        mtype, name, _ = _MODULE_SPECS[key]
        res = await client.post("/modules", headers=headers, json={"module_name": name, "module_type": mtype})
        assert res.status_code == 200, res.text
        ids[key] = res.json()["data"]["module_id"]
    return ids


def single_cluster_modules(ids: dict[str, int]) -> list[dict]:
    return [
        {"module_id": ids[key], "module_type": mtype, "display_name": name, "cluster": clusters}
        for key, (mtype, name, clusters) in _MODULE_SPECS.items()
    ]


def equipment_config(name: str, ids: dict[str, int], *, flow_recipe_ids=(), process_recipe_ids=(),
                     timetables=None, cluster_type="single_cluster") -> dict:
    return {
        "equipment_name": name, "cluster_type": cluster_type, "modules": single_cluster_modules(ids),
        "timetables": timetables or {}, "flow_recipe_ids": list(flow_recipe_ids),
        "process_recipe_ids": list(process_recipe_ids),
    }


def _fixed(value: str) -> dict:
    return {"useTimeTable": False, "fixedTime": value}


def _move(value: str = "5") -> dict:
    return {"withWafer": _fixed(value), "withoutWafer": _fixed(value), "sameTimeRegardlessOfWafer": True}


def time_configs(ids: dict[str, int], process_recipe_id: str) -> dict:
    """Complete module_time_configs for the path lp -> ll -> pm -> ll -> lp (02 §2.3)."""
    lp, ll, pm, r1, r2 = (ids[k] for k in MODULE_KEYS)
    return {
        str(ll): {"pumpTime": _fixed("30"), "ventTime": _fixed("20")},
        str(pm): {"processTimesPerRecipe": {process_recipe_id: _fixed("60")}},
        str(r1): {"moveTimes": {f"{lp}__{ll}": _move(), f"{ll}__{lp}": _move()}},
        str(r2): {"moveTimes": {f"{ll}__{pm}": _move(), f"{pm}__{ll}": _move()}},
    }


async def build_equipment(client, headers, name: str = "GenEq") -> dict:
    """Valid equipment + one process recipe + one flow recipe (lp->ll->pm->ll->lp).
    Returns {"equipment_id", "flow_recipe_id", "process_recipe_id", "modules": ids}."""
    ids = await create_module_set(client, headers)
    pr = (await client.post("/process-recipes", headers=headers, json={"process_recipe_name": "P"})).json()["data"]
    res = await client.put(f"/process-recipes/{pr['process_recipe_id']}/config", headers=headers, json={
        "process_recipe_name": "P", "user_added_process_modules": [ids["pm"]], "process_time": {str(ids["pm"]): 12.0}})
    assert res.status_code == 200, res.text
    fr = (await client.post("/flow-recipes", headers=headers, json={"flow_recipe_name": "F"})).json()["data"]
    res = await client.put(f"/flow-recipes/{fr['flow_recipe_id']}/config", headers=headers, json={
        "flow_recipe_name": "F", "num_process_steps": 1,
        "process_recipe_steps": [{"step": 1, "process_recipe_id": pr["process_recipe_id"]}],
        "module_sequence": [[str(ids["lp"])], [str(ids["ll"])], [str(ids["pm"])], [str(ids["ll"])], [str(ids["lp"])]]})
    assert res.status_code == 200, res.text
    eq = (await client.post("/equipment", headers=headers, json={"equipment_name": name})).json()["data"]
    res = await client.put(f"/equipment/{eq['equipment_id']}/config", headers=headers, json=equipment_config(
        name, ids, flow_recipe_ids=[fr["flow_recipe_id"]], process_recipe_ids=[pr["process_recipe_id"]]))
    assert res.status_code == 200, res.text
    return {"equipment_id": eq["equipment_id"], "flow_recipe_id": fr["flow_recipe_id"],
            "process_recipe_id": pr["process_recipe_id"], "modules": ids}


async def build_simulator(client, headers, name: str = "Sim") -> str:
    """Simulator wired to a valid equipment with complete time settings; returns its id."""
    built = await build_equipment(client, headers)
    sim = (await client.post("/simulators", headers=headers, json={"simulator_name": name})).json()["data"]
    sid = sim["simulator_id"]
    res = await client.put(f"/simulators/{sid}", headers=headers, json={"equipment_id": built["equipment_id"]})
    assert res.status_code == 200, res.text
    res = await client.put(f"/simulators/{sid}/config", headers=headers, json={
        "selected_flow_recipe_ids": [built["flow_recipe_id"]],
        "module_time_configs": time_configs(built["modules"], built["process_recipe_id"])})
    assert res.status_code == 200, res.text
    return sid
