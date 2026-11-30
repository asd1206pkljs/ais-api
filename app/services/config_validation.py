"""Validation rules shared by the API and the web UI (design doc 02 §2).

Pure functions over plain dicts: the services resolve database rows (module
types, equipment configs, recipe configs) and pass them in. Every problem is an
`Issue(field, message)`; `raise_if_invalid` turns a non-empty list into the
structured 422 (`{"error": summary, "errors": [{"field", "message"}]}`).
"""
from collections import Counter
from dataclasses import dataclass
from typing import Iterable

from app.exceptions import ValidationError

SINGLE_CLUSTER = "single_cluster"
DUAL_CLUSTER = "dual_cluster"
EFEM = "efem"
VC1 = "vacuum_cluster_1"
VC2 = "vacuum_cluster_2"

MODULE_TYPES = ("loadport", "loadlock", "aligner", "process_module", "robot", "buffer")
ALLOWED_CLUSTERS = {SINGLE_CLUSTER: (EFEM, VC1), DUAL_CLUSTER: (EFEM, VC1, VC2)}
MAX_COUNTS = {"loadport": 5, "loadlock": 10, "aligner": 4, "process_module": 16, "robot": 4, "buffer": 4}
MIN_COUNTS = {"loadport": 1, "loadlock": 1, "process_module": 1}
_TIME_KEYS = ("fixedTime", "fixedOpenTime", "fixedCloseTime")


@dataclass(frozen=True)
class Issue:
    field: str
    message: str

    def as_dict(self) -> dict:
        return {"field": self.field, "message": self.message}


def raise_if_invalid(issues: Iterable[Issue], summary: str) -> None:
    unique = list(dict.fromkeys(issues))
    if unique:
        raise ValidationError(f"{summary}: {unique[0].message}", errors=[i.as_dict() for i in unique])


# --- helpers --------------------------------------------------------------------------


def _as_int(value) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    try:
        return int(str(value).strip())
    except (ValueError, TypeError):
        return None


def _entry_clusters(entry: dict) -> list[str]:
    raw = entry.get("cluster") or []
    return [str(c) for c in raw if isinstance(c, str) and c]


def _entry_type(entry: dict, fallback: dict[int, str] | None) -> str:
    mtype = (entry.get("module_type") or "").strip()
    if mtype:
        return mtype
    mid = _as_int(entry.get("module_id"))
    return (fallback or {}).get(mid, "") if mid is not None else ""


def _placement_message(mtype: str, clusters: list[str], cluster_type: str) -> str | None:
    """None when the module sits where 02 §2.1 allows it, else the problem."""
    cset = set(clusters)
    if mtype in ("loadport", "aligner"):
        return None if cset == {EFEM} and len(clusters) == 1 else f"{mtype} must be in efem only"
    if mtype == "loadlock":
        return None if cset == {EFEM, VC1} and len(clusters) == 2 else "loadlock must be exactly [efem, vacuum_cluster_1]"
    if mtype == "buffer":
        if cluster_type == SINGLE_CLUSTER:
            return "buffer is not allowed in a single-cluster equipment"
        return None if cset == {VC1, VC2} and len(clusters) == 2 else "buffer must be exactly [vacuum_cluster_1, vacuum_cluster_2]"
    if mtype == "process_module":
        allowed = {VC1} if cluster_type == SINGLE_CLUSTER else {VC1, VC2}
        if len(clusters) == 1 and clusters[0] in allowed:
            return None
        return "process_module must be in exactly one of " + ", ".join(sorted(allowed))
    if mtype == "robot":
        allowed = {EFEM, VC1} if cluster_type == SINGLE_CLUSTER else {EFEM, VC1, VC2}
        if len(clusters) == 1 and clusters[0] in allowed:
            return None
        return "robot must be in exactly one of " + ", ".join(sorted(allowed))
    return f"unknown module type '{mtype}'"


# --- 2.1 equipment --------------------------------------------------------------------


def validate_equipment_config(cfg: dict, module_types: dict[int, str] | None = None) -> list[Issue]:
    """02 §2.1. `module_types` fills in entries whose module_type is blank."""
    cluster_type = cfg.get("cluster_type")
    if cluster_type not in ALLOWED_CLUSTERS:
        return [Issue("cluster_type", "cluster_type must be single_cluster or dual_cluster")]
    allowed = set(ALLOWED_CLUSTERS[cluster_type])
    issues: list[Issue] = []
    counts: Counter = Counter()
    clusters_present: set[str] = set()
    robots_in: Counter = Counter()
    pms_in: Counter = Counter()
    names: Counter = Counter()

    for i, entry in enumerate(cfg.get("modules") or []):
        field = f"modules[{i}]"
        mtype = _entry_type(entry, module_types)
        if mtype not in MODULE_TYPES:
            issues.append(Issue(f"{field}.module_type", "module_type is required"))
            continue
        clusters = _entry_clusters(entry)
        if not clusters:
            issues.append(Issue(f"{field}.cluster", "at least one cluster is required"))
            continue
        bad = [c for c in clusters if c not in allowed]
        if bad:
            issues.append(Issue(f"{field}.cluster", f"cluster '{bad[0]}' is not allowed in a {cluster_type} equipment"))
            continue
        message = _placement_message(mtype, clusters, cluster_type)
        if message:
            issues.append(Issue(f"{field}.cluster", message))
        counts[mtype] += 1
        clusters_present.update(clusters)
        if mtype == "robot":
            robots_in.update(clusters)
        if mtype == "process_module":
            pms_in.update(clusters)
        name = str(entry.get("display_name") or "").strip()
        if name:
            names[name] += 1

    for mtype, limit in MAX_COUNTS.items():
        if counts[mtype] > limit:
            issues.append(Issue("modules", f"at most {limit} {mtype} modules are allowed (found {counts[mtype]})"))
    for mtype, minimum in MIN_COUNTS.items():
        if counts[mtype] < minimum:
            issues.append(Issue("modules", f"at least {minimum} {mtype} module is required"))
    for cluster in sorted(clusters_present):
        if robots_in[cluster] < 1:
            issues.append(Issue("modules", f"cluster '{cluster}' has no robot"))
    if cluster_type == DUAL_CLUSTER:
        if counts["buffer"] < 1:
            issues.append(Issue("modules", "a dual-cluster equipment needs at least one buffer"))
        if pms_in[VC2] < 1:
            issues.append(Issue("modules", "vacuum_cluster_2 needs at least one process_module"))
        if robots_in[VC2] < 1:
            issues.append(Issue("modules", "vacuum_cluster_2 needs at least one robot"))
    for name, n in names.items():
        if n > 1:
            issues.append(Issue("modules", f"duplicate module name '{name}'"))
    return issues


# --- 2.2 recipes ----------------------------------------------------------------------


def equipment_module_types(equipment: dict) -> dict[int, str]:
    out: dict[int, str] = {}
    for entry in equipment.get("modules") or []:
        mid = _as_int(entry.get("module_id"))
        if mid is not None:
            out[mid] = (entry.get("module_type") or "").strip()
    return out


def equipment_module_clusters(equipment: dict) -> dict[int, set[str]]:
    out: dict[int, set[str]] = {}
    for entry in equipment.get("modules") or []:
        mid = _as_int(entry.get("module_id"))
        if mid is not None:
            out[mid] = set(_entry_clusters(entry))
    return out


def validate_process_recipe_config(
    cfg: dict, *, module_types: dict[int, str], equipment_module_ids: set[int] | None
) -> list[Issue]:
    """02 §2.2 first bullet. `equipment_module_ids` is None while the recipe is
    not attached to an equipment yet (then only the module type is checked)."""
    issues: list[Issue] = []
    ids = cfg.get("user_added_process_modules") or []
    if not ids:
        issues.append(Issue("user_added_process_modules", "at least one process module is required"))
    seen: set[int] = set()
    for i, raw in enumerate(ids):
        field = f"user_added_process_modules[{i}]"
        mid = _as_int(raw)
        if mid is None:
            issues.append(Issue(field, "must be a module id"))
            continue
        if mid in seen:
            issues.append(Issue(field, f"module {mid} is listed twice"))
        seen.add(mid)
        if equipment_module_ids is not None and mid not in equipment_module_ids:
            issues.append(Issue(field, f"module {mid} is not part of this equipment"))
            continue
        mtype = module_types.get(mid)
        if mtype is None:
            issues.append(Issue(field, f"module {mid} not found"))
        elif mtype != "process_module":
            issues.append(Issue(field, f"module {mid} is a {mtype}, not a process module"))
    return issues


def parse_module_sequence(cfg: dict) -> tuple[list[list[int]], list[Issue]]:
    steps: list[list[int]] = []
    issues: list[Issue] = []
    for i, step in enumerate(cfg.get("module_sequence") or []):
        ids = [_as_int(x) for x in (step or [])]
        if not ids or any(x is None for x in ids):
            issues.append(Issue(f"module_sequence[{i}]", "each step needs at least one module id"))
            steps.append([x for x in ids if x is not None])
            continue
        steps.append(ids)  # type: ignore[arg-type]
    return steps, issues


def _shared_cluster_with_robot(
    prev: list[int], nxt: list[int], clusters: dict[int, set[str]], robots_in: set[str]
) -> bool:
    for a in prev:
        for b in nxt:
            if (clusters.get(a, set()) & clusters.get(b, set())) & robots_in:
                return True
    return False


def _robot_clusters(equipment: dict) -> set[str]:
    out: set[str] = set()
    for entry in equipment.get("modules") or []:
        if (entry.get("module_type") or "") == "robot":
            out.update(_entry_clusters(entry))
    return out


def validate_flow_recipe_config(
    cfg: dict,
    *,
    known_process_recipe_ids: set[str],
    module_types: dict[int, str],
    equipment: dict | None,
    assigned_pm_ids: set[int],
) -> list[Issue]:
    """02 §2.2 bullets 2-4. Reachability needs the equipment layout and is
    skipped while the recipe is not attached to an equipment."""
    issues: list[Issue] = []
    steps = cfg.get("process_recipe_steps") or []
    n = _as_int(cfg.get("num_process_steps")) or 0
    numbers = sorted(_as_int(s.get("step")) or 0 for s in steps)
    if numbers != list(range(1, n + 1)):
        issues.append(Issue("process_recipe_steps", f"steps must be exactly 1..{n} with no gaps"))
    for i, step in enumerate(steps):
        if str(step.get("process_recipe_id")) not in known_process_recipe_ids:
            issues.append(Issue(f"process_recipe_steps[{i}].process_recipe_id", "process recipe not found"))

    sequence, parse_issues = parse_module_sequence(cfg)
    issues.extend(parse_issues)
    if not sequence or parse_issues:
        return issues
    eq_ids = set(equipment_module_types(equipment)) if equipment is not None else None
    for i, ids in enumerate(sequence):
        field = f"module_sequence[{i}]"
        for mid in ids:
            if eq_ids is not None and mid not in eq_ids:
                issues.append(Issue(field, f"module {mid} is not part of this equipment"))
            elif module_types.get(mid) is None:
                issues.append(Issue(field, f"module {mid} not found"))
            elif module_types[mid] == "process_module" and mid not in assigned_pm_ids:
                issues.append(Issue(field, f"process module {mid} is not assigned to any process recipe of this flow"))
    for index in (0, len(sequence) - 1):
        if any(module_types.get(mid) != "loadport" for mid in sequence[index]):
            issues.append(Issue(f"module_sequence[{index}]", "first and last steps must contain loadports only"))
    if equipment is not None:
        clusters = equipment_module_clusters(equipment)
        robots = _robot_clusters(equipment)
        for i in range(1, len(sequence)):
            if not _shared_cluster_with_robot(sequence[i - 1], sequence[i], clusters, robots):
                issues.append(Issue(f"module_sequence[{i}]", "not reachable from the previous step by any robot"))
    return issues


# --- 2.3 simulator time settings -------------------------------------------------------


def _time_number(raw) -> float | None:
    """float value of a time field; None when blank or not a number."""
    if raw is None or raw == "":
        return None
    if isinstance(raw, bool):
        return None
    try:
        return float(raw)
    except (ValueError, TypeError):
        return None


def _check_time_values(node, path: str, issues: list[Issue]) -> None:
    if not isinstance(node, dict):
        return
    for key, value in node.items():
        child = f"{path}.{key}"
        if key in _TIME_KEYS:
            if value in (None, ""):
                continue
            number = _time_number(value)
            if number is None or number < 0:
                issues.append(Issue(child, "time must be a number >= 0"))
        else:
            _check_time_values(value, child, issues)


def has_time(cfg) -> bool:
    """A TimeConfig counts as set when it uses a timetable or has a numeric fixedTime >= 0."""
    if not isinstance(cfg, dict):
        return False
    if cfg.get("useTimeTable"):
        return True
    number = _time_number(cfg.get("fixedTime"))
    return number is not None and number >= 0


def has_positive_time(cfg) -> bool:
    if not isinstance(cfg, dict):
        return False
    if cfg.get("useTimeTable"):
        return True
    number = _time_number(cfg.get("fixedTime"))
    return number is not None and number > 0


def _has_move_time(move_cfg) -> bool:
    if not isinstance(move_cfg, dict):
        return False
    return has_time(move_cfg.get("withWafer")) and (
        bool(move_cfg.get("sameTimeRegardlessOfWafer")) or has_time(move_cfg.get("withoutWafer"))
    )


def _robots_between(prev: list[int], nxt: list[int], clusters: dict[int, set[str]], robots: dict[int, set[str]]) -> list[int]:
    out: list[int] = []
    for rid, rclusters in robots.items():
        if any((clusters.get(a, set()) & rclusters) for a in prev) and any((clusters.get(b, set()) & rclusters) for b in nxt):
            out.append(rid)
    return sorted(out)


def _path_time_issues(
    merged: dict, flow: dict, equipment: dict, process_recipes: dict[str, dict], issues: list[Issue]
) -> None:
    types = equipment_module_types(equipment)
    clusters = equipment_module_clusters(equipment)
    robots = {mid: cl for mid, cl in clusters.items() if types.get(mid) == "robot"}
    sequence, parse_issues = parse_module_sequence(flow)
    if parse_issues:
        return
    recipe_ids = [str(s.get("process_recipe_id")) for s in flow.get("process_recipe_steps") or []]
    for ids in sequence:
        for mid in ids:
            tt = merged.get(str(mid)) or {}
            if types.get(mid) == "process_module":
                for pr_id in recipe_ids:
                    pr = process_recipes.get(pr_id)
                    if pr is None or mid not in {_as_int(x) for x in pr.get("user_added_process_modules") or []}:
                        continue
                    if not has_positive_time((tt.get("processTimesPerRecipe") or {}).get(pr_id)):
                        issues.append(Issue(f"module_time_configs.{mid}.processTimesPerRecipe.{pr_id}",
                                            "process time (> 0) is required"))
            elif types.get(mid) == "loadlock":
                for key in ("pumpTime", "ventTime"):
                    if not has_time(tt.get(key)):
                        issues.append(Issue(f"module_time_configs.{mid}.{key}", f"{key} is required"))
    for i in range(1, len(sequence)):
        for a in sequence[i - 1]:
            for b in sequence[i]:
                movers = _robots_between([a], [b], clusters, robots)
                if not movers:
                    continue
                key = f"{a}__{b}"
                if not any(_has_move_time(((merged.get(str(r)) or {}).get("moveTimes") or {}).get(key)) for r in movers):
                    issues.append(Issue(f"module_time_configs.{movers[0]}.moveTimes.{key}",
                                        f"move time for {a} -> {b} is required"))


def validate_simulator_config(
    cfg: dict,
    *,
    equipment: dict | None,
    flow_recipes: dict[str, dict],
    process_recipes: dict[str, dict],
) -> list[Issue]:
    """02 §2.3. `flow_recipes` maps the selected flow recipe ids that exist on
    the equipment to their configs; `process_recipes` those they reference.
    Without an equipment only the value format can be checked."""
    issues: list[Issue] = []
    time_configs = cfg.get("module_time_configs") or {}
    for mid, tt in time_configs.items():
        _check_time_values(tt, f"module_time_configs.{mid}", issues)
    if equipment is None:
        return issues
    eq_flow_ids = {str(x) for x in equipment.get("flow_recipe_ids") or []}
    for i, fid in enumerate(cfg.get("selected_flow_recipe_ids") or []):
        if str(fid) not in eq_flow_ids or str(fid) not in flow_recipes:
            issues.append(Issue(f"selected_flow_recipe_ids[{i}]", "flow recipe is not part of this equipment"))
    merged = {**{str(k): v for k, v in (equipment.get("timetables") or {}).items()},
              **{str(k): v for k, v in time_configs.items()}}
    for fid in cfg.get("selected_flow_recipe_ids") or []:
        flow = flow_recipes.get(str(fid))
        if flow is not None:
            _path_time_issues(merged, flow, equipment, process_recipes, issues)
    return issues
