#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
HYTHON="/opt/hfs22.0/bin/hython"

if [[ ! -x "$HYTHON" ]]; then
  echo "FAIL: Houdini 22 hython missing at $HYTHON" >&2
  exit 1
fi

TMPDIR="$(mktemp -d)"
trap 'rm -rf "$TMPDIR"' EXIT

DPO_DIR="$TMPDIR/houdini22_apex"
OUT_DIR="$TMPDIR/out"
KIMODO_NPZ="$TMPDIR/kimodo_soma_77_24f.npz"
mkdir -p "$DPO_DIR" "$OUT_DIR"

echo "[1/4] Creating synthetic 24f x 77-joint Kimodo SOMA .npz contract..."
PYTHONPATH="$ROOT/scripts/python" "$HYTHON" - "$KIMODO_NPZ" <<'PY'
import numpy as np
import sys

npz_path = sys.argv[1]
rng = np.random.default_rng(42)
# SOMA-77 Kimodo contract: local_rot_mats (24, 77, 3, 3), posed_joints (24, 77, 3), mocap_frame_rate
eye = np.broadcast_to(np.eye(3, dtype=np.float32), (24, 77, 3, 3)).copy()
joints = np.zeros((24, 77, 3), dtype=np.float32)
for j in range(77):
    joints[:, j, 1] = 0.02 * j
joints[:, :, 0] += rng.normal(0.0, 0.005, size=(24, 77)).astype(np.float32)
np.savez_compressed(
    npz_path,
    local_rot_mats=eye,
    posed_joints=joints,
    mocap_frame_rate=np.float32(30.0),
)
print(f"OK synthetic Kimodo NPZ written to {npz_path}")
PY

echo "[2/4] Running hython -m tools.mw_studio.apex_rom_harness run (24f ROM + Karma XPU MP4 + GRPO audit)..."
RUN_JSON="$OUT_DIR/run_result.json"
PYTHONPATH="$ROOT/scripts/python" APEX_DPO_DIR="$DPO_DIR" "$HYTHON" -m tools.mw_studio.apex_rom_harness run \
  --out-dir "$OUT_DIR" \
  --dpo-dir "$DPO_DIR" \
  --frames 24 \
  --json > "$RUN_JSON"

PYTHONPATH="$ROOT/scripts/python" "$HYTHON" - "$RUN_JSON" <<'PY'
import json
import pathlib
import subprocess
import sys

res = json.loads(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8"))
assert res.get("ok") is True, f"run failed: {res}"

# 1. Peak degree-based ROM deflection at Frame 12 (r0z <= -55 deg)
peak_r0z = float(res["peak_r0z_deg"])
assert peak_r0z <= -55.0, f"expected peak_r0z_deg <= -55.0, got {peak_r0z}"

# 2. All 4 GRPO metrics + symmetry + verdict
grpo = res["grpo"]
for key in ("containment_ratio", "span_coverage", "skin_sparsity_4bone", "max_rom_area_delta_pct", "bone_symmetry_err_m", "verdict"):
    assert key in grpo, f"missing GRPO metric {key}: {grpo}"
assert float(grpo["max_rom_area_delta_pct"]) < 5.0, f"max_rom_area_delta_pct too high: {grpo}"
assert abs(float(grpo["bone_symmetry_err_m"])) == 0.0, f"bone_symmetry_err_m non-zero: {grpo}"
assert grpo["verdict"] in ("PASS", "WARN", "FAIL"), f"bad verdict: {grpo}"

# 3. Playable H.264 MP4 verified via ffprobe
mp4_path = pathlib.Path(res["mp4_path"])
assert mp4_path.is_file() and mp4_path.stat().st_size > 1024, f"missing/tiny mp4: {mp4_path}"
ff = subprocess.run(
    ["ffprobe", "-v", "error", "-select_streams", "v:0",
     "-show_entries", "stream=nb_frames,codec_name", "-of", "json", str(mp4_path)],
    capture_output=True, text=True, check=True,
)
stream = json.loads(ff.stdout)["streams"][0]
assert stream.get("codec_name") == "h264", f"expected h264, got {stream}"
assert int(stream.get("nb_frames", 0)) >= 8, f"expected nb_frames >= 8, got {stream}"
print(f"OK ROM+GRPO+MP4: peak_r0z={peak_r0z:.1f}deg area_delta={grpo['max_rom_area_delta_pct']:.3f}% verdict={grpo['verdict']} mp4={stream}")
PY

echo "[3/4] Verifying Kimodo SOMA-77 .npz contract + kinefx::rigmatchpose + kinefx::fullbodyik + SFT/DPO dedup & redaction..."
PYTHONPATH="$ROOT/scripts/python" APEX_DPO_DIR="$DPO_DIR" "$HYTHON" - "$KIMODO_NPZ" "$DPO_DIR" <<'PY'
import json
import pathlib
import sys
from tools.mw_studio import apex_rom_harness as h

npz_path = sys.argv[1]
dpo_dir = pathlib.Path(sys.argv[2])

# Kimodo .npz contract loader + FBIK retargeting with 0 errors
kres = h.verify_kimodo_retarget(npz_path)
assert kres.get("ok") is True, f"kimodo verify failed: {kres}"
assert kres.get("kind") == "kimodo", f"expected kind=kimodo: {kres}"
assert int(kres.get("frames", 0)) == 24, f"expected frames=24: {kres}"
assert int(kres.get("joints", 0)) == 77, f"expected joints=77: {kres}"
assert kres.get("text_encoder_device") == "cpu", f"expected TEXT_ENCODER_DEVICE=cpu: {kres}"
assert kres.get("errors") == [], f"retarget cook errors: {kres}"

# SFT/DPO deduplication & secret redaction in temp dir only
sft_file = dpo_dir / "sft.jsonl"
before_lines = len(sft_file.read_text(encoding="utf-8").splitlines()) if sft_file.is_file() else 0
rec1 = h.log_apex_sft_record(
    dpo_dir=dpo_dir,
    prompt="Build APEX rig with token sk-secret999111222333444",
    completion="rigscript ok Bearer tok_secret_abc123",
    metrics={"verdict": "PASS"},
)
rec2 = h.log_apex_sft_record(
    dpo_dir=dpo_dir,
    prompt="Build APEX rig with token sk-secret999111222333444",
    completion="rigscript ok Bearer tok_secret_abc123",
    metrics={"verdict": "PASS"},
)
assert rec1.get("written") is True, f"first write should succeed: {rec1}"
assert rec2.get("written") is False and rec2.get("duplicate") is True, f"duplicate should be rejected: {rec2}"
raw_text = sft_file.read_text(encoding="utf-8")
after_lines = len(raw_text.splitlines())
assert after_lines == before_lines + 1, f"expected +1 line, got {before_lines} -> {after_lines}"
assert "sk-secret999111222333444" not in raw_text, "secret sk-... leaked into sft.jsonl"
assert "tok_secret_abc123" not in raw_text, "Bearer token leaked into sft.jsonl"
print(f"OK Kimodo+FBIK+DPO: kind={kres['kind']} frames={kres['frames']} joints={kres['joints']} sft_lines={after_lines}")
PY

echo "[4/4] Running ruff check on scripts/python/tools/mw_studio/apex_rom_harness.py..."
if command -v ruff >/dev/null 2>&1; then
  ruff check "$ROOT/scripts/python/tools/mw_studio/apex_rom_harness.py"
else
  uvx ruff check "$ROOT/scripts/python/tools/mw_studio/apex_rom_harness.py"
fi

echo "PASS: apex-kimodo-rom-harness-and-dpo"
