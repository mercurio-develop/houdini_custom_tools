#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
echo "[smoke] 09/h22-graph-inspector-and-diagnostics in $ROOT"

/opt/hfs22.0/bin/hython - "$ROOT" <<'PY'
import json
import sys
from pathlib import Path
import hou

repo = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(repo / "scripts" / "python"))

from tools.mw_studio.h22_graph_inspector import (
    color_code_network_boxes,
    generate_auto_docs,
    inspect_network,
    trace_dependencies,
)
from tools.mw_studio.h22_vex_patcher import get_wrangle_state, patch_vex_wrangle

hou.hipFile.clear(suppress_save_prompt=True)
geo = hou.node("/obj").createNode("geo", "inspect_demo", run_init_scripts=False)

grid = geo.createNode("grid", "base_grid")
grid.parm("rows").set(12)
grid.parm("cols").set(12)

w1 = geo.createNode("attribwrangle", "init_velocity")
w1.setInput(0, grid)
w1.parm("snippet").set("v@v = set(0, 1.0, 0);\nv@Cd = set(0.2, 0.7, 0.9);")

w2 = geo.createNode("attribwrangle", "advect_points")
w2.setInput(0, w1)
w2.parm("snippet").set("v@P += v@v * 0.25;")

nrm = geo.createNode("normal", "compute_normals")
nrm.setInput(0, w2)

out = geo.createNode("null", "OUT_FINAL")
out.setInput(0, nrm)
out.setDisplayFlag(True)
out.setRenderFlag(True)

# NetworkBox grouping VEX stage
nb = geo.createNetworkBox("vex_stage_box")
nb.setComment("VEX Velocity Stage")
nb.addNode(w1)
nb.addNode(w2)

# Intentionally disconnected dead node
dead = geo.createNode("box", "unused_orphan_box")
assert dead is not None

# 1. Inspect network (NetworkBoxes, non-default parms, Stage Map, attribute flow, diagnostics)
rep = inspect_network("/obj/inspect_demo")
assert rep["ok"] is True, rep
assert len(rep["network_boxes"]) == 1, rep["network_boxes"]
assert rep["network_boxes"][0]["comment"] == "VEX Velocity Stage"

nodes_by_name = {n["name"]: n for n in rep["nodes"]}
assert "base_grid" in nodes_by_name
assert nodes_by_name["base_grid"]["non_default_parms"].get("rows") == 12
assert len(nodes_by_name["base_grid"]["non_default_parms"]) <= 8, "Should only serialize non-default parms"

stages = rep["stage_map"]
assert 1 <= len(stages) <= 8, f"Expected 1..8 stages, got {len(stages)}"

aflow = rep["attribute_flow"]
assert "v" in aflow and "init_velocity" in aflow["v"]["written_by"], aflow
assert "advect_points" in aflow["v"]["read_by"], aflow
assert "Cd" in aflow and "init_velocity" in aflow["Cd"]["written_by"], aflow

diag = rep["diagnostics"]
assert "unused_orphan_box" in diag["dead_nodes"], diag
assert len(diag["cook_profile"]) >= 4, diag
assert diag["geometry_audit"]["points"] == 144, diag["geometry_audit"]
assert diag["geometry_audit"]["has_normals"] is True, diag["geometry_audit"]

# Dependency trace
dep = trace_dependencies("/obj/inspect_demo/OUT_FINAL")
assert dep["ok"] is True and "/obj/inspect_demo/base_grid" in dep["upstream"], dep

# Color-coded NetworkBoxes & Markdown Auto-Docs
box_res = color_code_network_boxes("/obj/inspect_demo")
assert box_res["ok"] is True and box_res["updated"] >= 1
docs_md = generate_auto_docs(rep)
assert "# Network Auto-Docs" in docs_md and "VEX Velocity Stage" in docs_md and "unused_orphan_box" in docs_md

# 2. Safe cook-checked VEX Wrangle Patcher (stale guard + valid patch + broken VEX rollback)
st0 = get_wrangle_state("/obj/inspect_demo/init_velocity")
assert st0["ok"] is True and st0["sha256"]

# Stale hash must refuse cleanly
stale_res = patch_vex_wrangle(
    "/obj/inspect_demo/init_velocity",
    "v@v = set(0, 99, 0);",
    expected_sha256="0000stalehash",
)
assert stale_res["ok"] is False and stale_res["reason"] == "stale_hash", stale_res

# Valid VEX patch must succeed & cook cleanly
ok_res = patch_vex_wrangle(
    "/obj/inspect_demo/init_velocity",
    "v@v = set(0, 2.5, 0);\nv@Cd = set(0.9, 0.4, 0.1);",
    expected_sha256=st0["sha256"],
)
assert ok_res["ok"] is True and ok_res["cooked"] is True and ok_res["rolled_back"] is False, ok_res
v0 = w1.geometry().points()[0].attribValue("v")
assert abs(float(v0[1]) - 2.5) < 1e-4, f"Expected v.y=2.5 after patch, got {v0}"

# Broken VEX must fail cook and auto-rollback verbatim
bad_res = patch_vex_wrangle(
    "/obj/inspect_demo/init_velocity",
    "v@v = broken_unclosed_call(;",
    expected_sha256=ok_res["new_sha256"],
)
assert bad_res["ok"] is False and bad_res["rolled_back"] is True, bad_res
assert w1.parm("snippet").eval() == "v@v = set(0, 2.5, 0);\nv@Cd = set(0.9, 0.4, 0.1);"
v_after = w1.geometry().points()[0].attribValue("v")
assert abs(float(v_after[1]) - 2.5) < 1e-4, "Rollback did not restore cookable geometry"

print("INSPECTOR_SMOKE:", json.dumps({"ok": True, "stages": len(stages), "dead_nodes": diag["dead_nodes"], "rollback": True}))
print("All checks passed!")
PY

echo "PASS: 99-h22-graph-inspector-and-diagnostics.sh"
