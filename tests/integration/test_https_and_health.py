"""REQUIRE_HTTPS middleware and the liveness probe."""
import pytest

from app.config import settings


@pytest.mark.asyncio
async def test_health_is_public(client):
    res = await client.get("/health")
    assert res.status_code == 200 and res.json()["data"] == {"status": "ok"}


@pytest.mark.asyncio
async def test_require_https_rejects_plain_requests_except_probes(client, monkeypatch, test_user):
    from tests.conftest import bearer

    monkeypatch.setattr(settings, "REQUIRE_HTTPS", True)
    res = await client.get("/users/me", headers=bearer(test_user))
    assert res.status_code == 426 and res.json() == {
        "success": False, "data": None, "error": "HTTPS required", "errors": None, "metadata": None}
    assert (await client.get("/health")).status_code == 200
    assert (await client.get("/openapi.json")).status_code == 200
    res = await client.get("/users/me", headers={**bearer(test_user), "X-Forwarded-Proto": "https"})
    assert res.status_code == 200
    res = await client.get("/users/me", headers={**bearer(test_user), "X-Forwarded-Proto": "https, http"})
    assert res.status_code == 200
    monkeypatch.setattr(settings, "REQUIRE_HTTPS", False)
    assert (await client.get("/users/me", headers=bearer(test_user))).status_code == 200
