"""Design doc 02 §2 rules, shared with the web UI, and the structured 422 envelope."""
import pytest

from app.exception_handlers import loc_to_field
from app.exceptions import ValidationError
from app.services.config_validation import (
    Issue,
    raise_if_invalid,
    validate_equipment_config,
    validate_flow_recipe_config,
    validate_process_recipe_config,
    validate_simulator_config,
)

LP, LL, PM, R1, R2, BUF, PM2, R3, AL = 1, 2, 3, 4, 5, 6, 7, 8, 9


def _mod(mid, mtype, clusters, name=None):
    return {"module_id": mid, "module_type": mtype, "display_name": name or f"{mtype}{mid}", "cluster": clusters}


def single():
    return {"equipment_name": "E", "cluster_type": "single_cluster", "modules": [
        _mod(LP, "loadport", ["efem"]), _mod(LL, "loadlock", ["efem", "vacuum_cluster_1"]),
        _mod(PM, "process_module", ["vacuum_cluster_1"]), _mod(R1, "robot", ["efem"]),
        _mod(R2, "robot", ["vacuum_cluster_1"]),
    ], "timetables": {}, "flow_recipe_ids": ["f1"], "process_recipe_ids": ["p1"]}


def dual():
    cfg = single()
    cfg["cluster_type"] = "dual_cluster"
    cfg["modules"] += [_mod(BUF, "buffer", ["vacuum_cluster_1", "vacuum_cluster_2"]),
                       _mod(PM2, "process_module", ["vacuum_cluster_2"]), _mod(R3, "robot", ["vacuum_cluster_2"])]
    return cfg


def fields(issues):
    return [i.field for i in issues]


# --- 2.1 equipment ---------------------------------------------------------------------------


def test_valid_single_and_dual_layouts_pass():
    assert validate_equipment_config(single()) == []
    assert validate_equipment_config(dual()) == []


def test_single_cluster_rejects_buffer_and_second_vacuum_cluster():
    cfg = single()
    cfg["modules"].append(_mod(BUF, "buffer", ["vacuum_cluster_1", "vacuum_cluster_2"]))
    issues = validate_equipment_config(cfg)
    assert fields(issues) == ["modules[5].cluster"] and "vacuum_cluster_2" in issues[0].message
    cfg["modules"][5] = _mod(BUF, "buffer", ["vacuum_cluster_1"])
    issues = validate_equipment_config(cfg)
    assert issues == [Issue("modules[5].cluster", "buffer is not allowed in a single-cluster equipment")]


def test_placement_rules():
    cfg = single()
    cfg["modules"][0] = _mod(LP, "loadport", ["vacuum_cluster_1"])
    assert "loadport must be in efem only" in [i.message for i in validate_equipment_config(cfg)]
    cfg = single()
    cfg["modules"][1] = _mod(LL, "loadlock", ["efem"])
    assert fields(validate_equipment_config(cfg))[0] == "modules[1].cluster"
    cfg = single()
    cfg["modules"][2] = _mod(PM, "process_module", ["efem"])
    assert fields(validate_equipment_config(cfg))[0] == "modules[2].cluster"
    cfg = single()
    cfg["modules"][3] = _mod(R1, "robot", ["efem", "vacuum_cluster_1"])
    assert fields(validate_equipment_config(cfg))[0] == "modules[3].cluster"
    cfg = dual()
    cfg["modules"][5] = _mod(BUF, "buffer", ["vacuum_cluster_2"])
    assert fields(validate_equipment_config(cfg)) == ["modules[5].cluster"]
    cfg = single()
    cfg["modules"].append(_mod(AL, "aligner", ["efem"]))
    assert validate_equipment_config(cfg) == []


def test_minimum_and_maximum_counts():
    empty = {"equipment_name": "E", "cluster_type": "single_cluster", "modules": []}
    messages = [i.message for i in validate_equipment_config(empty)]
    assert any("loadport" in m for m in messages) and any("loadlock" in m for m in messages)
    assert any("process_module" in m for m in messages)
    cfg = single()
    del cfg["modules"][4]  # no vacuum robot
    assert "cluster 'vacuum_cluster_1' has no robot" in [i.message for i in validate_equipment_config(cfg)]
    cfg = single()
    cfg["modules"] += [_mod(100 + i, "loadport", ["efem"]) for i in range(5)]
    assert any("at most 5 loadport" in i.message for i in validate_equipment_config(cfg))
    cfg = dual()
    cfg["modules"] = [m for m in cfg["modules"] if m["module_id"] not in (BUF, PM2, R3)]
    messages = [i.message for i in validate_equipment_config(cfg)]
    assert any("buffer" in m for m in messages) and any("vacuum_cluster_2 needs at least one process_module" in m for m in messages)
    assert any("vacuum_cluster_2 needs at least one robot" in m for m in messages)


def test_names_types_and_cluster_type():
    cfg = single()
    cfg["modules"][0]["display_name"] = cfg["modules"][2]["display_name"] = "same"
    assert any("duplicate module name 'same'" in i.message for i in validate_equipment_config(cfg))
    cfg = single()
    cfg["modules"][2]["module_type"] = ""
    issues = validate_equipment_config(cfg)
    # The untyped entry is reported and, not being counted, also trips the minimum-count rule.
    assert fields(issues) == ["modules[2].module_type", "modules"]
    assert validate_equipment_config(cfg, {PM: "process_module"}) == []
    cfg["modules"][2]["cluster"] = []
    assert fields(validate_equipment_config(cfg, {PM: "process_module"}))[0] == "modules[2].cluster"
    assert validate_equipment_config({"cluster_type": "triple"}) == [
        Issue("cluster_type", "cluster_type must be single_cluster or dual_cluster")]


# --- 2.2 recipes -------------------------------------------------------------------------------


def test_process_recipe_rules():
    types = {PM: "process_module", LL: "loadlock"}
    assert validate_process_recipe_config({"user_added_process_modules": [PM]}, module_types=types,
                                          equipment_module_ids=None) == []
    assert fields(validate_process_recipe_config({"user_added_process_modules": []}, module_types=types,
                                                 equipment_module_ids=None)) == ["user_added_process_modules"]
    issues = validate_process_recipe_config({"user_added_process_modules": [LL, 99, PM, PM]}, module_types=types,
                                            equipment_module_ids={PM, LL})
    assert fields(issues) == ["user_added_process_modules[0]", "user_added_process_modules[1]",
                              "user_added_process_modules[3]"]
    assert "not a process module" in issues[0].message and "not part of this equipment" in issues[1].message
    assert "listed twice" in issues[2].message


def _flow(seq):
    return {"flow_recipe_name": "F", "num_process_steps": 1,
            "process_recipe_steps": [{"step": 1, "process_recipe_id": "p1"}], "module_sequence": seq}


TYPES = {LP: "loadport", LL: "loadlock", PM: "process_module", R1: "robot", R2: "robot"}


def test_flow_recipe_steps_and_path_rules():
    ok = _flow([[str(LP)], [str(LL)], [str(PM)], [str(LL)], [str(LP)]])
    assert validate_flow_recipe_config(ok, known_process_recipe_ids={"p1"}, module_types=TYPES, equipment=single(),
                                       assigned_pm_ids={PM}) == []
    # Steps must be 1..n contiguous and reference known recipes.
    bad = {**ok, "num_process_steps": 2, "process_recipe_steps": [{"step": 1, "process_recipe_id": "p1"},
                                                                  {"step": 3, "process_recipe_id": "zz"}]}
    issues = validate_flow_recipe_config(bad, known_process_recipe_ids={"p1"}, module_types=TYPES, equipment=None,
                                         assigned_pm_ids={PM})
    assert fields(issues) == ["process_recipe_steps", "process_recipe_steps[1].process_recipe_id"]
    # First/last loadport only; process modules must be assigned to a step recipe.
    issues = validate_flow_recipe_config(_flow([[str(LL)], [str(PM)], [str(LP)]]), known_process_recipe_ids={"p1"},
                                         module_types=TYPES, equipment=None, assigned_pm_ids=set())
    assert fields(issues) == ["module_sequence[1]", "module_sequence[0]"]
    # Unknown / foreign modules.
    issues = validate_flow_recipe_config(_flow([[str(LP)], ["42"], [str(LP)]]), known_process_recipe_ids={"p1"},
                                         module_types=TYPES, equipment=single(), assigned_pm_ids={PM})
    assert issues[0] == Issue("module_sequence[1]", "module 42 is not part of this equipment")
    # Reachability: loadport (efem) -> process module (vacuum) has no shared cluster.
    issues = validate_flow_recipe_config(_flow([[str(LP)], [str(PM)], [str(LP)]]), known_process_recipe_ids={"p1"},
                                         module_types=TYPES, equipment=single(), assigned_pm_ids={PM})
    assert fields(issues) == ["module_sequence[1]", "module_sequence[2]"]
    # Malformed step ids.
    issues = validate_flow_recipe_config(_flow([[str(LP)], ["x"], [str(LP)]]), known_process_recipe_ids={"p1"},
                                         module_types=TYPES, equipment=None, assigned_pm_ids={PM})
    assert fields(issues) == ["module_sequence[1]"]


# --- 2.3 simulator ------------------------------------------------------------------------------


def _fixed(v):
    return {"useTimeTable": False, "fixedTime": v}


def _move():
    return {"withWafer": _fixed("5"), "withoutWafer": _fixed("4"), "sameTimeRegardlessOfWafer": False}


def complete_times():
    return {
        str(LL): {"pumpTime": _fixed("30"), "ventTime": _fixed("20")},
        str(PM): {"processTimesPerRecipe": {"p1": _fixed("60")}},
        str(R1): {"moveTimes": {f"{LP}__{LL}": _move(), f"{LL}__{LP}": _move()}},
        str(R2): {"moveTimes": {f"{LL}__{PM}": _move(), f"{PM}__{LL}": _move()}},
    }


FLOWS = {"f1": _flow([[str(LP)], [str(LL)], [str(PM)], [str(LL)], [str(LP)]])}
RECIPES = {"p1": {"user_added_process_modules": [PM]}}


def test_simulator_time_rules():
    cfg = {"selected_flow_recipe_ids": ["f1"], "module_time_configs": complete_times()}
    assert validate_simulator_config(cfg, equipment=single(), flow_recipes=FLOWS, process_recipes=RECIPES) == []
    # Equipment timetables count: the simulator may override only part of them.
    eq = single()
    eq["timetables"] = complete_times()
    assert validate_simulator_config({"selected_flow_recipe_ids": ["f1"], "module_time_configs": {}}, equipment=eq,
                                     flow_recipes=FLOWS, process_recipes=RECIPES) == []
    # Missing values are reported with full field paths.
    issues = validate_simulator_config({"selected_flow_recipe_ids": ["f1"], "module_time_configs": {}},
                                       equipment=single(), flow_recipes=FLOWS, process_recipes=RECIPES)
    got = set(fields(issues))
    assert f"module_time_configs.{PM}.processTimesPerRecipe.p1" in got
    assert f"module_time_configs.{LL}.pumpTime" in got and f"module_time_configs.{LL}.ventTime" in got
    assert f"module_time_configs.{R1}.moveTimes.{LP}__{LL}" in got and f"module_time_configs.{R2}.moveTimes.{PM}__{LL}" in got
    # Process time must be > 0; a timetable counts as set.
    times = complete_times()
    times[str(PM)]["processTimesPerRecipe"]["p1"] = _fixed("0")
    issues = validate_simulator_config({"selected_flow_recipe_ids": ["f1"], "module_time_configs": times},
                                       equipment=single(), flow_recipes=FLOWS, process_recipes=RECIPES)
    assert fields(issues) == [f"module_time_configs.{PM}.processTimesPerRecipe.p1"]
    times[str(PM)]["processTimesPerRecipe"]["p1"] = {"useTimeTable": True, "fixedTime": ""}
    assert validate_simulator_config({"selected_flow_recipe_ids": ["f1"], "module_time_configs": times},
                                     equipment=single(), flow_recipes=FLOWS, process_recipes=RECIPES) == []


def test_simulator_value_format_and_selection():
    bad = {"selected_flow_recipe_ids": [], "module_time_configs": {
        "9": {"pumpTime": {"fixedTime": "abc"}, "door": {"fixedOpenTime": "-1", "fixedCloseTime": ""}}}}
    issues = validate_simulator_config(bad, equipment=None, flow_recipes={}, process_recipes={})
    assert fields(issues) == ["module_time_configs.9.pumpTime.fixedTime", "module_time_configs.9.door.fixedOpenTime"]
    issues = validate_simulator_config({"selected_flow_recipe_ids": ["nope"], "module_time_configs": {}},
                                       equipment=single(), flow_recipes={}, process_recipes={})
    assert issues == [Issue("selected_flow_recipe_ids[0]", "flow recipe is not part of this equipment")]


# --- envelope -----------------------------------------------------------------------------------


def test_raise_if_invalid_builds_structured_error():
    raise_if_invalid([], "ignored")
    with pytest.raises(ValidationError) as excinfo:
        raise_if_invalid([Issue("a", "x"), Issue("a", "x"), Issue("b", "y")], "Config is invalid")
    assert str(excinfo.value) == "Config is invalid: x"
    assert excinfo.value.errors == [{"field": "a", "message": "x"}, {"field": "b", "message": "y"}]


def test_loc_to_field():
    assert loc_to_field(("body", "modules", 3, "cluster")) == "modules[3].cluster"
    assert loc_to_field(("body", "train_steps")) == "train_steps"
    assert loc_to_field(("query", "limit")) == "query.limit"
    assert loc_to_field(("body",)) == "body"
