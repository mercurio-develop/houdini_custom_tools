#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
echo "[smoke] 09/h22-isolated-verifying-builder in $ROOT"

/opt/hfs22.0/bin/hython - "$ROOT" <<'PY'
import json
import math
import sys
import tempfile
from pathlib import Path

repo = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(repo / "scripts" / "python"))

from tools.mw_studio.h22_agent_sandbox import run_verified_build
from tools.mw_studio.h22_creative_presets import (
    VELOCITY_PRESETS,
    build_procedural_packer,
    build_velocity_field_sop,
)
from tools.mw_studio.h22_verifiers import (
    probe_node_schema,
    query_crucible_recipes,
    verify_solaris_stage,
)

# 1. Live Houdini 22.0.429 node schema probe + Crucible FTS5 knowledge grounding
schema = probe_node_schema("Sop", "shrinkwrap::2.0")
assert schema["ok"] is True and schema["exists"] is True, schema
assert "shrinkamount" in schema["parms"], schema["parms"]

recipes = query_crucible_recipes("vex", limit=3)
assert isinstance(recipes, list)

# 2. All 4 VEX velocity field presets (Crown, Swirl, Tendril, Orbital) + procedural packer
assert set(VELOCITY_PRESETS) == {"crown", "swirl", "tendril", "orbital"}
vel_stats = {}
for preset in ("crown", "swirl", "tendril", "orbital"):
    vres = build_velocity_field_sop(preset, strength=2.0, seed=7)
    assert vres["ok"] is True, vres
    assert vres["point_count"] > 20, vres
    assert vres["mean_speed"] > 0.05 and math.isfinite(vres["mean_speed"]), vres
    vel_stats[preset] = round(vres["mean_speed"], 3)

pack_res = build_procedural_packer(rows=4, cols=6, jitter=0.15, seed=11)
assert pack_res["ok"] is True and pack_res["prim_count"] > 40, pack_res

# 3. Full isolated Procedural SOP + Reusable HDA verified build (fresh-instance sweep + Karma XPU preview)
with tempfile.TemporaryDirectory(prefix="h22_verifying_builder_smoke_") as td:
    lib_root = Path(td)
    rep = run_verified_build(
        lib_root,
        prompt="Build a parametric stepped stone monolith HDA with adjustable width and height",
        domain="sop_hda",
        hda_name="mw_stepped_monolith",
        render_preview=True,
        preview_res=256,
        preview_spp=4,
    )
    assert rep["ok"] is True, rep
    run_dir = Path(rep["run_dir"])
    assert run_dir.is_dir()
    assert Path(rep["hda_file"]).is_file(), rep
    assert Path(rep["showcase_hip"]).is_file(), rep
    assert Path(rep["preview_usd"]).is_file(), rep

    # Verify clean-reload HDA parameter sweep succeeded with changing geometry sizes
    sweep = rep["verification"]["hda_sweep"]
    assert sweep["ok"] is True and len(sweep["samples"]) == 3, sweep
    widths = [s["bbox_size"][0] for s in sweep["samples"]]
    assert widths[0] < widths[1] < widths[2], f"Expected monotonically growing swept widths, got {widths}"

    # Verify Solaris preview USD passes strict usdchecker + MTLX audit
    sol = verify_solaris_stage(Path(rep["preview_usd"]))
    assert sol["ok"] is True and sol["usdchecker_ok"] is True and sol["mtlx_ok"] is True, sol

    # Verify real Karma XPU proof PNG
    png = Path(rep["karma_preview_png"])
    assert png.is_file() and png.stat().st_size > 1500, rep
    png_bytes = png.stat().st_size

print(
    "VERIFYING_BUILDER_SMOKE:",
    json.dumps(
        {
            "ok": True,
            "vel_presets": vel_stats,
            "packer_prims": pack_res["prim_count"],
            "hda_widths": widths,
            "karma_png_bytes": png_bytes,
            "crucible_hits": len(recipes),
        }
    ),
)
print("All checks passed!")
PY

echo "PASS: 99-h22-isolated-verifying-builder.sh"
