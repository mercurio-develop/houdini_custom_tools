#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
echo "[smoke] 10/h22-visual-video-harness in $ROOT"

/opt/hfs22.0/bin/hython - "$ROOT" <<'PY'
import json
import subprocess
import sys
import tempfile
from pathlib import Path

repo = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(repo / "scripts" / "python"))

from tools.mw_studio.h22_repair_dpo_logger import (
    dataset_stats,
    log_repair_dpo,
    log_verified_sft,
)
from tools.mw_studio.h22_video_harness import render_video_harness


def _ffprobe_info(mp4: Path) -> dict:
    p = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-count_frames",
            "-show_entries",
            "stream=codec_name,width,height,nb_read_frames",
            "-of",
            "json",
            str(mp4),
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    data = json.loads(p.stdout)
    assert data.get("streams"), f"No video stream in {mp4}: {data}"
    return data["streams"][0]


with tempfile.TemporaryDirectory(prefix="h22_video_harness_smoke_") as td:
    tdir = Path(td)

    # 1. Default Fast Turntable + HDA Parameter Sweep MP4 (6 frames, 256px, 4 spp for fast smoke)
    sweep_mp4 = tdir / "sweep_proof.mp4"
    rep_sweep = render_video_harness(
        out_mp4=sweep_mp4,
        mode="sweep",
        frames=6,
        fps=6,
        res=256,
        spp=4,
        title="HDA Parameter Sweep + 360 Turntable",
    )
    assert rep_sweep["ok"] is True, rep_sweep
    assert sweep_mp4.is_file() and sweep_mp4.stat().st_size > 5000, rep_sweep
    probe_sweep = _ffprobe_info(sweep_mp4)
    assert probe_sweep["codec_name"] == "h264", probe_sweep
    assert int(probe_sweep["nb_read_frames"]) >= 6, probe_sweep
    manifest_p = Path(rep_sweep["manifest_path"])
    assert manifest_p.is_file(), rep_sweep
    manifest = json.loads(manifest_p.read_text(encoding="utf-8"))
    assert manifest["mode"] == "sweep" and len(manifest["chapters"]) >= 2, manifest

    # 2. Step-by-Step Build Timelapse MP4
    tl_mp4 = tdir / "timelapse_proof.mp4"
    rep_tl = render_video_harness(
        out_mp4=tl_mp4,
        mode="timelapse",
        frames=8,
        fps=4,
        res=256,
        spp=4,
        title="Procedural Build Timelapse",
    )
    assert rep_tl["ok"] is True, rep_tl
    assert tl_mp4.is_file() and tl_mp4.stat().st_size > 5000, rep_tl
    probe_tl = _ffprobe_info(tl_mp4)
    assert probe_tl["codec_name"] == "h264", probe_tl
    assert int(probe_tl["nb_read_frames"]) >= 8, probe_tl

    # 3. Automatic Verified SFT & Repair DPO Dataset Logger (dedup + secret scrubbing)
    ds_dir = tdir / "dataset"
    s1 = log_verified_sft(
        prompt="Create a stepped stone monolith HDA with promoted height and bevel parameters",
        code="# token sk-1234567890abcdef1234567890abcdef\nnode = geo.createNode('box')\n",
        domain="sop_hda",
        verifier_summary={"usdchecker": True, "mtlx_ok": True},
        video_mp4=str(sweep_mp4),
        dataset_dir=ds_dir,
    )
    assert s1["ok"] is True and s1["written"] is True, s1
    # Duplicate should be deduplicated cleanly
    s1_dup = log_verified_sft(
        prompt="Create a stepped stone monolith HDA with promoted height and bevel parameters",
        code="# token sk-1234567890abcdef1234567890abcdef\nnode = geo.createNode('box')\n",
        domain="sop_hda",
        verifier_summary={"usdchecker": True, "mtlx_ok": True},
        video_mp4=str(sweep_mp4),
        dataset_dir=ds_dir,
    )
    assert s1_dup["ok"] is True and s1_dup["written"] is False and s1_dup["duplicate"] is True, s1_dup

    d1 = log_repair_dpo(
        prompt="Create a convex collision hull simproxy in Houdini 22",
        rejected_code="hull = geo.createNode('convexhull') # AIzaSyD1234567890abcdef1234567890abcd",
        chosen_code="hull = geo.createNode('shrinkwrap::2.0')",
        houdini_error="hou.OperationFailed: Invalid node type name: convexhull",
        fix_summary="Replaced deprecated convexhull with H22 shrinkwrap::2.0",
        domain="sop_simproxy",
        dataset_dir=ds_dir,
    )
    assert d1["ok"] is True and d1["written"] is True, d1

    sft_text = (ds_dir / "sft.jsonl").read_text(encoding="utf-8")
    dpo_text = (ds_dir / "dpo.jsonl").read_text(encoding="utf-8")
    assert "sk-1234567890abcdef" not in sft_text, "Secret leaked into SFT JSONL!"
    assert "AIzaSyD1234567890" not in dpo_text, "Secret leaked into DPO JSONL!"
    assert "[REDACTED]" in sft_text and "[REDACTED]" in dpo_text

    st = dataset_stats(ds_dir)
    assert st["ok"] is True and st["sft_count"] == 1 and st["dpo_count"] == 1, st

    print(
        "H22_VIDEO_HARNESS_SMOKE:",
        json.dumps(
            {
                "ok": True,
                "sweep_bytes": sweep_mp4.stat().st_size,
                "sweep_frames": int(probe_sweep["nb_read_frames"]),
                "timelapse_bytes": tl_mp4.stat().st_size,
                "timelapse_frames": int(probe_tl["nb_read_frames"]),
                "renderer": rep_sweep.get("renderer"),
                "sft_count": st["sft_count"],
                "dpo_count": st["dpo_count"],
            }
        ),
    )
print("All checks passed!")
PY

echo "PASS: 99-h22-visual-video-harness.sh"
