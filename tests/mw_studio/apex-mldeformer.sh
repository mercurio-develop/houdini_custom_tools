#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT"

HYTHON="${HYTHON:-/opt/hfs22.0/bin/hython}"
if [[ ! -x "$HYTHON" ]]; then
  echo "FAIL: Houdini 22 hython not found at $HYTHON (override with HYTHON=...)" >&2
  exit 1
fi

TMPDIR_SMOKE="$(mktemp -d -t apex-mldeformer-smoke-XXXXXX)"
trap 'rm -rf "$TMPDIR_SMOKE"' EXIT

echo "[1/3] Probing Houdini 22 ML Deformer SOPs + onnxruntime via tools.mw_studio.apex_ml_deformer..."
PYTHONPATH="$ROOT/scripts/python${PYTHONPATH:+:$PYTHONPATH}" "$HYTHON" -m tools.mw_studio.apex_ml_deformer verify \
  --out-dir "$TMPDIR_SMOKE/ml_verify" > "$TMPDIR_SMOKE/verify.json"

python3 - "$TMPDIR_SMOKE/verify.json" <<'PY'
import json, pathlib, sys
d = json.loads(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8"))
assert d.get("ok") is True, f"verify not ok: {d}"
ver = str(d.get("houdini_version") or "")
assert ver.startswith("22."), f"expected Houdini 22.x, got {ver!r}"
sops = d.get("wired_sops") or []
for req in ("ml_posegenerate", "ml_poseserialize", "ml_example", "pca", "ml_deform", "apex::addmldeformer", "onnx"):
    assert req in sops, f"missing required H22 ML Deformer SOP {req!r} in {sops}"
ort = d.get("onnxruntime") or {}
assert ort.get("available") is True and ort.get("version"), f"onnxruntime check failed: {ort}"
assert ort.get("inference_ok") is True, f"onnxruntime inference check failed: {ort}"
manifest = pathlib.Path(d.get("training_manifest", ""))
assert manifest.is_file(), f"training manifest missing: {manifest}"
mdata = json.loads(manifest.read_text(encoding="utf-8"))
assert mdata.get("pose_count", 0) >= 8, f"expected >= 8 synthetic poses: {mdata}"
print("OK H22 ML Deformer:", ver, "ORT:", ort["version"], "SOPs:", len(sops), "poses:", mdata["pose_count"])
PY

echo "[2/3] Checking atomic run-job progress runner (ml_deformer_setup) in scratch dir..."
python3 - "$TMPDIR_SMOKE/job.json" <<'PY'
import json, pathlib, sys
job = {
    "id": "smoke_job_ml",
    "status": "queued",
    "progress_pct": 0,
    "completed_steps": 0,
    "total_steps": 2,
    "steps": [
        {"id": "ml_sops", "status": "pending"},
        {"id": "ort_verify", "status": "pending"},
    ],
    "log_tail": [],
}
pathlib.Path(sys.argv[1]).write_text(json.dumps(job, indent=2), encoding="utf-8")
PY
PYTHONPATH="$ROOT/scripts/python${PYTHONPATH:+:$PYTHONPATH}" "$HYTHON" -m tools.mw_studio.apex_ml_deformer run-job \
  --job-json "$TMPDIR_SMOKE/job.json" \
  --action ml_deformer_setup \
  --out-dir "$TMPDIR_SMOKE/job_out" \
  --poses 8 --pca-dim 4 > "$TMPDIR_SMOKE/job_res.json"
python3 - "$TMPDIR_SMOKE/job.json" <<'PY'
import json, pathlib, sys
j = json.loads(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8"))
assert j.get("status") == "done", f"job did not finish done: {j}"
assert j.get("progress_pct") == 100, f"job progress not 100: {j}"
assert all(s.get("status") == "done" for s in j["steps"]), f"steps not all done: {j['steps']}"
print("OK atomic run-job updated job.json to status=done progress_pct=100")
PY

echo "[3/3] Checking Python lint (ruff, fail-closed) on scripts/python/tools/mw_studio/apex_ml_deformer.py..."
if command -v ruff >/dev/null 2>&1; then
  ruff check scripts/python/tools/mw_studio/apex_ml_deformer.py
elif python3 -m ruff --version >/dev/null 2>&1; then
  python3 -m ruff check scripts/python/tools/mw_studio/apex_ml_deformer.py
else
  echo "FAIL: ruff not available on PATH or via python3 -m ruff" >&2
  exit 1
fi

echo "PASS: apex-mldeformer"
