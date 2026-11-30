"""Simulator lifecycle over HTTP, including eqp_model generation/bundle and the
internal (API-key) entry points used by training servers."""
import io
import json
import tarfile

import pytest

from tests.conftest import bearer, build_equipment, make_user, time_configs

INTERNAL = {"X-Api-Key": "test-internal-key"}


@pytest.mark.asyncio
async def test_simulator_crud_copy_and_sharing(client, test_user, other_user):
    me, other = bearer(test_user), bearer(other_user)
    sim = (await client.post("/simulators", headers=me, json={"simulator_name": "S"})).json()["data"]
    sid = sim["simulator_id"]
    assert sim["viewers"] == [] and sim["owner_id"] == str(test_user.user_id)

    # Without an equipment only value formats are checked (02 §2.3).
    res = await client.put(f"/simulators/{sid}/config", headers=me,
                           json={"selected_flow_recipe_ids": ["x"], "module_time_configs": {"1": {"a": 1}}})
    assert res.status_code == 200
    res = await client.put(f"/simulators/{sid}/config", headers=me, json={
        "selected_flow_recipe_ids": [], "module_time_configs": {"1": {"pumpTime": {"fixedTime": "-3"}}}})
    assert res.status_code == 422
    assert res.json()["errors"] == [{"field": "module_time_configs.1.pumpTime.fixedTime",
                                     "message": "time must be a number >= 0"}]
    assert (await client.get(f"/simulators/{sid}/config", headers=me)).json()["data"]["selected_flow_recipe_ids"] == ["x"]
    res = await client.put(f"/simulators/{sid}", headers=me, json={"simulator_name": "S2", "save_status": "complete"})
    assert res.json()["data"]["simulator_name"] == "S2"
    assert (await client.get(f"/simulators/{sid}", headers=me)).json()["data"]["save_status"] == "complete"

    # copy needs view access; the copy belongs to the copier
    assert (await client.post(f"/simulators/{sid}/copy", headers=other, json={"simulator_name": "c"})).status_code == 403
    uid = str(other_user.user_id)
    res = await client.post(f"/simulators/{sid}/viewers", headers=me, json={"user_id": uid})
    assert uid in res.json()["data"]["viewers"]
    res = await client.post(f"/simulators/{sid}/copy", headers=other, json={"simulator_name": "copy"})
    assert res.status_code == 200, res.text
    copy = res.json()["data"]
    assert copy["owner_id"] == uid
    assert (await client.get(f"/simulators/{copy['simulator_id']}/config", headers=other)).json()["data"]["selected_flow_recipe_ids"] == ["x"]
    assert (await client.get(f"/simulators/{copy['simulator_id']}", headers=me)).status_code == 403

    res = await client.post(f"/simulators/{sid}/editors", headers=me, json={"user_id": uid})
    assert uid in res.json()["data"]["editors"]
    res = await client.delete(f"/simulators/{sid}/editors/{uid}", headers=me)
    assert uid not in res.json()["data"]["editors"] and uid in res.json()["data"]["viewers"]
    res = await client.delete(f"/simulators/{sid}/viewers/{uid}", headers=me)
    assert res.json()["data"]["viewers"] == []

    assert (await client.delete(f"/simulators/{sid}", headers=other)).status_code == 403
    assert (await client.delete(f"/simulators/{sid}", headers=me)).status_code == 200
    assert (await client.get(f"/simulators/{sid}", headers=me)).status_code == 404


@pytest.mark.asyncio
async def test_generate_and_bundle_follow_access(client, db_session, test_user, other_user, admin_user):
    me, other, admin = bearer(test_user), bearer(other_user), bearer(admin_user)
    built = await build_equipment(client, me)
    eid, fr_id, pr_id, ids = built["equipment_id"], built["flow_recipe_id"], built["process_recipe_id"], built["modules"]

    sim = (await client.post("/simulators", headers=me, json={"simulator_name": "Gen"})).json()["data"]
    sid = sim["simulator_id"]
    assert (await client.post(f"/simulators/{sid}/generate", headers=me)).status_code == 404  # no equipment yet
    res = await client.put(f"/simulators/{sid}", headers=me, json={"equipment_id": eid})
    assert res.status_code == 200, res.text

    # Incomplete time settings for the selected path are refused with field paths (02 §2.3).
    res = await client.put(f"/simulators/{sid}/config", headers=me,
                           json={"selected_flow_recipe_ids": [fr_id], "module_time_configs": {}})
    assert res.status_code == 422, res.text
    fields = {e["field"] for e in res.json()["errors"]}
    assert f"module_time_configs.{ids['pm']}.processTimesPerRecipe.{pr_id}" in fields
    assert f"module_time_configs.{ids['ll']}.pumpTime" in fields
    assert f"module_time_configs.{ids['r1']}.moveTimes.{ids['lp']}__{ids['ll']}" in fields
    res = await client.put(f"/simulators/{sid}/config", headers=me, json={
        "selected_flow_recipe_ids": ["not-on-this-equipment"], "module_time_configs": time_configs(ids, pr_id)})
    assert res.status_code == 422 and res.json()["errors"][0]["field"] == "selected_flow_recipe_ids[0]"
    res = await client.put(f"/simulators/{sid}/config", headers=me,
                           json={"selected_flow_recipe_ids": [fr_id], "module_time_configs": time_configs(ids, pr_id)})
    assert res.status_code == 200, res.text

    res = await client.post(f"/simulators/{sid}/generate", headers=me)
    assert res.status_code == 200, res.text
    assert res.json()["data"]["eqp_model"].startswith("GenEq--") and "/" not in res.json()["data"]["eqp_model"]
    res = await client.post(f"/equipment/{eid}/generate", headers=me)
    assert res.status_code == 200, res.text
    assert res.json()["data"] == {"eqp_model": "GenEq"}

    # Viewers cannot generate (it is an edit-level action); admins cannot read content.
    uid = str(other_user.user_id)
    await client.post(f"/simulators/{sid}/viewers", headers=me, json={"user_id": uid})
    assert (await client.post(f"/simulators/{sid}/generate", headers=other)).status_code == 403
    assert (await client.post(f"/simulators/{sid}/bundle", headers=admin)).status_code == 403
    assert (await client.post(f"/equipment/{eid}/generate", headers=admin)).status_code == 403

    # Training servers use the internal key and get a tarball with eqp_model/ at the root.
    res = await client.post(f"/simulators/{sid}/bundle", headers=INTERNAL)
    assert res.status_code == 200, res.text
    assert res.headers["content-type"] == "application/gzip"
    with tarfile.open(fileobj=io.BytesIO(res.content), mode="r:gz") as tar:
        names = tar.getnames()
        env = json.load(tar.extractfile("eqp_model/env_config.json"))
        lots = json.load(tar.extractfile("eqp_model/materials/lot_history.json"))
    assert "eqp_model" in names and env["cluster_type"] == "single_cluster"
    # Generation is deterministic per simulator (seeded lot history).
    res = await client.post(f"/simulators/{sid}/bundle", headers=INTERNAL)
    with tarfile.open(fileobj=io.BytesIO(res.content), mode="r:gz") as tar:
        assert json.load(tar.extractfile("eqp_model/materials/lot_history.json")) == lots
    res = await client.get("/simulators", headers=INTERNAL)
    assert res.status_code == 200 and any(s["simulator_id"] == sid for s in res.json()["data"])
    assert (await client.get("/simulators", headers={"X-Api-Key": "wrong"})).status_code == 401

    # A simulator whose equipment access was revoked can no longer be generated by that user.
    editor = await make_user(db_session)
    ed = bearer(editor)
    await client.post(f"/shares/simulator/{sid}", headers=me, json={"principal_type": "user", "email": editor.user_email, "permission": "edit"})
    assert (await client.post(f"/simulators/{sid}/generate", headers=ed)).status_code == 403  # no equipment access
    await client.post(f"/shares/equipment/{eid}", headers=me, json={"principal_type": "user", "email": editor.user_email})
    assert (await client.post(f"/simulators/{sid}/generate", headers=ed)).status_code == 200
