#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
HYTHON="/opt/hfs22.0/bin/hython"
USDCHECKER="/opt/hfs22.0/bin/usdchecker"

if [[ ! -x "$HYTHON" ]]; then
  echo "FAIL: Houdini 22 hython missing at $HYTHON" >&2
  exit 1
fi
if [[ ! -x "$USDCHECKER" ]]; then
  echo "FAIL: Houdini 22 usdchecker missing at $USDCHECKER" >&2
  exit 1
fi

TMPDIR="$(mktemp -d)"
trap 'rm -rf "$TMPDIR"' EXIT

OUT_FULL="$TMPDIR/rig_full"
OUT_MIN="$TMPDIR/rig_min"

echo "[1/5] Running hython -m tools.mw_studio.apex_autorig_engine build (full modular stack, default_mid)..."
PYTHONPATH="$ROOT/scripts/python" "$HYTHON" -m tools.mw_studio.apex_autorig_engine build \
  --profile default_mid \
  --components fk_base,biped_ikfk,ribbon_spine,reverse_foot,head_eye_lookat \
  --out-dir "$OUT_FULL"

echo "[2/5] Running selective component toggle check (fk_base,ribbon_spine only)..."
PYTHONPATH="$ROOT/scripts/python" "$HYTHON" -m tools.mw_studio.apex_autorig_engine build \
  --profile default_mid \
  --components fk_base,ribbon_spine \
  --out-dir "$OUT_MIN"

echo "[3/5] Verifying live H22 version, manifest invariants, .bgeo.sc packed APEX prims, and apex.Graph()..."
PYTHONPATH="$ROOT/scripts/python" "$HYTHON" - "$OUT_FULL" "$OUT_MIN" <<'PY'
import json
import pathlib
import sys
import hou
from tools.mw_studio import apex_autorig_engine as eng

ver = hou.applicationVersion()
assert ver[:2] == (22, 0), f"expected Houdini 22.0.x, got {ver}"

assert eng.BIHARMONIC_PROFILES["default_mid"]["tet_scale"] == 0.050
assert eng.BIHARMONIC_PROFILES["default_mid"]["max_tet"] == 0.100
assert eng.BIHARMONIC_PROFILES["hero_high"]["tet_scale"] == 0.028
assert eng.BIHARMONIC_PROFILES["hero_high"]["max_tet"] == 0.055

out_full = pathlib.Path(sys.argv[1])
out_min = pathlib.Path(sys.argv[2])

manifest_path = out_full / "rig_manifest.json"
assert manifest_path.is_file(), f"missing {manifest_path}"
m = json.loads(manifest_path.read_text(encoding="utf-8"))

assert m["profile"] == "default_mid", m
assert m["tet_scale"] == 0.050 and m["max_tet"] == 0.100, m
assert m["capture_errors"] == [], f"capture errors: {m['capture_errors']}"
assert m["apex_pack_errors"] == [], f"apex pack errors: {m['apex_pack_errors']}"
assert m["apex_packed_prims"] >= 2, f"expected >=2 packed prims, got {m['apex_packed_prims']}"
assert m["skin_sparsity_4bone"] >= 0.90, f"expected sparsity >=0.90, got {m['skin_sparsity_4bone']}"
assert m["graph_compile_errors"] == [], f"apex.Graph compile errors: {m['graph_compile_errors']}"
assert m["graph_nodes"] >= 2, f"expected >=2 apex.Graph nodes, got {m['graph_nodes']}"
assert m["usdchecker_rc"] == 0, f"usdchecker failed: {m}"

expected_full = ["fk_base", "biped_ikfk", "ribbon_spine", "reverse_foot", "head_eye_lookat"]
assert m["enabled_components"] == expected_full, (m["enabled_components"], expected_full)
assert m["mapcharacter_cooked"] is True, m

for key in ("hip_path", "bgeo_path", "usda_path"):
    p = pathlib.Path(m[key])
    assert p.is_file() and p.stat().st_size > 0, f"missing/empty {key}: {p}"

# Independently inspect packed APEX character .bgeo.sc
geo = hou.Geometry()
geo.loadFromFile(m["bgeo_path"])
n_prims = len(geo.prims())
assert n_prims >= 2, f"independent .bgeo.sc read expected >=2 prims, got {n_prims}"

# Verify UsdSkel contents in .usda
usda_text = pathlib.Path(m["usda_path"]).read_text(encoding="utf-8", errors="replace")
assert "SkelRoot" in usda_text and "Skeleton" in usda_text, "exported .usda missing UsdSkel SkelRoot/Skeleton"

# Verify selective component toggle run
m_min = json.loads((out_min / "rig_manifest.json").read_text(encoding="utf-8"))
assert m_min["enabled_components"] == ["fk_base", "ribbon_spine"], m_min["enabled_components"]
assert m_min["capture_errors"] == [] and m_min["apex_pack_errors"] == [], m_min
assert m_min["usdchecker_rc"] == 0, m_min

print(
    f"OK H22={ver[0]}.{ver[1]}.{ver[2]} "
    f"packed_prims={n_prims} sparsity4={m['skin_sparsity_4bone']:.4f} "
    f"graph_nodes={m['graph_nodes']} components={len(m['enabled_components'])}"
)
PY

echo "[4/5] Running independent /opt/hfs22.0/bin/usdchecker --strict on exported UsdSkel..."
"$USDCHECKER" --strict "$OUT_FULL/character.usda"
"$USDCHECKER" --strict "$OUT_MIN/character.usda"

echo "[5/5] Running ruff check scripts/python/tools/mw_studio/apex_autorig_engine.py..."
ruff check "$ROOT/scripts/python/tools/mw_studio/apex_autorig_engine.py"

echo "PASS: apex-composable-autorig-engine"
