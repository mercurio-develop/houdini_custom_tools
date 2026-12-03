#!/usr/bin/env bash
# Smoke test for 11_apex_autorig_ml_framework / apex-skeleton-and-unirig-bridge
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
cd "$ROOT"

HYTHON="/opt/hfs22.0.429/bin/hython"
if [[ ! -x "$HYTHON" ]]; then
  HYTHON="$(command -v hython || echo /opt/hfs22.0/bin/hython)"
fi

TMP="$(mktemp -d /tmp/mw-apex-skel-smoke.XXXXXX)"
trap 'rm -rf "$TMP"' EXIT

echo "=== 1. Pure-Python guide joint fit, symmetry, containment, backend status, and mocked external adapters ==="
PYTHONPATH="$ROOT/scripts/python" python3 - "$TMP" <<'PY'
import pathlib, sys
from unittest import mock
from tools.mw_studio import apex_skeleton_bridge as bridge

assert "default_mid" in bridge.PREP_PROFILES and bridge.PREP_PROFILES["default_mid"]["vdb_voxel"] == 0.032
assert "hero_high" in bridge.PREP_PROFILES and bridge.PREP_PROFILES["hero_high"]["vdb_voxel"] == 0.020

base_joints = bridge.default_biped_guide_joints()
names = {j["name"] for j in base_joints}
for req in ("C_pelvis", "C_spine01", "C_spine02", "C_chest", "C_neck", "C_head",
            "L_clavicle", "R_clavicle", "L_upperarm", "R_upperarm", "L_thigh", "R_thigh"):
    assert req in names, f"missing canonical joint {req}"

bbox = ((-0.45, 0.0, -0.22), (0.45, 1.82, 0.22))
fitted = bridge.fit_guide_joints_to_bbox(base_joints, bbox)
sym_err = bridge.measure_mirror_symmetry(fitted)
contain = bridge.measure_containment(fitted, bbox)
assert sym_err <= 1e-4, f"bone_symmetry_err_m={sym_err} > 1e-4"
assert contain >= 0.90, f"containment_ratio={contain} < 0.90"

st = bridge.backend_status()
assert set(st["backends"]) >= {"native_guide", "skintokens", "unirig"}, st
assert st["backends"]["native_guide"]["available"] is True
assert st["default"] == "native_guide"

# Mocked subprocess adapter test (zero downloads, zero GPU needed)
tmp = pathlib.Path(sys.argv[1])
fake_mesh = tmp / "char.glb"
fake_mesh.write_bytes(b"glTF")
calls = []
def fake_run(cmd, cwd=None, capture_output=True, text=True, check=False):
    calls.append(cmd)
    out_idx = cmd.index("--output") + 1
    pathlib.Path(cmd[out_idx]).write_bytes(b"FBX")
    return mock.Mock(returncode=0, stderr="")

fake_unirig = tmp / "unirig_repo"
(fake_unirig / "launch" / "inference").mkdir(parents=True)
(fake_unirig / "launch" / "inference" / "generate_skeleton.sh").write_text("#!/bin/sh\n")
with mock.patch.object(bridge, "UNIRIG_ROOT", fake_unirig), \
     mock.patch.object(bridge, "gpu_exclusive_for_comfy", side_effect=lambda **kw: mock.MagicMock(__enter__=lambda s: None, __exit__=lambda s, *a: False)), \
     mock.patch("subprocess.run", side_effect=fake_run):
    res = bridge._run_external_backend("unirig", fake_mesh, tmp / "unirig_out")
    assert res["ok"] is True and res["backend"] == "unirig", res
    assert calls and "--input" in calls[0] and "--output" in calls[0], calls
print(f"OK pure-python: joints={len(fitted)} sym_err={sym_err:.6f} contain={contain:.2f} backends={sorted(st['backends'])}")
PY

echo "=== 2. CLI status JSON (zero downloads) ==="
STATUS_JSON="$(PYTHONPATH="$ROOT/scripts/python" python3 -m tools.mw_studio.apex_skeleton_bridge status --json)"
python3 -c 'import json,sys; d=json.loads(sys.argv[1]); assert d["default"]=="native_guide" and set(d["backends"])>={"native_guide","skintokens","unirig"}' "$STATUS_JSON"
echo "OK CLI status JSON"

echo "=== 3. Live Houdini 22.0.429 pre-rig prep, island guard, kinefx::rigdoctor, skeletonmirror ==="
test -x "$HYTHON" || { echo "FAIL: hython not found at $HYTHON"; exit 1; }
cat > "$TMP/check_h22.py" <<'PY'
import json, pathlib, sys
import hou
from tools.mw_studio.apex_skeleton_bridge import run_skeleton_bridge

ver = hou.applicationVersion()
assert ver[:2] == (22, 0), f"expected Houdini 22.0, got {ver}"

out_dir = pathlib.Path(sys.argv[1])
report = run_skeleton_bridge(
    mesh_path=None,
    out_dir=out_dir,
    profile="default_mid",
    backend="native_guide",
    use_hython=True,
)
assert report["ok"] is True, report
assert str(report.get("houdini_version", "")).startswith("22.0"), report
assert report["cook_errors"] == 0, report
assert report["island_count"] >= 1, report
assert report["rigdoctor_has_transform"] is True, report
assert report["rigdoctor_has_localtransform"] is True, report
assert report["skeletonmirror_cooked"] is True, report
assert report["bone_symmetry_err_m"] <= 1e-4, report
assert report["containment_ratio"] >= 0.90, report

bgeo = pathlib.Path(report["skeleton_bgeo"])
rep_json = pathlib.Path(report["report_json"])
assert bgeo.is_file() and bgeo.stat().st_size > 100, f"missing bgeo: {bgeo}"
assert rep_json.is_file(), f"missing report: {rep_json}"

# Independently load bgeo via hou.Geometry and verify cooked attributes
loaded_geo = hou.Geometry()
loaded_geo.loadFromFile(str(bgeo))
assert len(loaded_geo.points()) == 22, f"expected 22 joints, got {len(loaded_geo.points())}"
assert len(loaded_geo.prims()) >= 20, f"expected >=20 bone prims, got {len(loaded_geo.prims())}"
assert loaded_geo.findPointAttrib("name") is not None, "bgeo missing @name"
assert loaded_geo.findPointAttrib("transform") is not None, "bgeo missing 3@transform"
assert loaded_geo.findPointAttrib("localtransform") is not None, "bgeo missing 4@localtransform"

loaded = json.loads(rep_json.read_text())
assert loaded["backend"] == "native_guide" and loaded["ok"] is True
print(f"OK hython H{hou.applicationVersionString()}: pts={len(loaded_geo.points())} prims={len(loaded_geo.prims())} islands={report['island_count']} sym={report['bone_symmetry_err_m']:.6f}")
PY
PYTHONPATH="$ROOT/scripts/python" "$HYTHON" "$TMP/check_h22.py" "$TMP"

echo "=== 4. Ruff lint ==="
if command -v ruff >/dev/null 2>&1; then
  ruff check scripts/python/tools/mw_studio/apex_skeleton_bridge.py
else
  echo "SKIP: ruff not installed"
fi
echo "ALL PASS: apex-skeleton-and-unirig-bridge"
