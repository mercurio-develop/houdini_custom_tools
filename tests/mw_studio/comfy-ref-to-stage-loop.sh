#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
echo "[smoke] 09/comfy-ref-to-stage-loop in $ROOT"

python3 - "$ROOT" <<'PY'
import json
import sys
import tempfile
from pathlib import Path
from PIL import Image

repo = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(repo / "scripts" / "python"))

from tools.mw_studio.h22_comfy_stage_loop import (
    analyze_reference_image,
    karma_to_lookdev_ideas,
    reference_to_stage_brief,
)

live_lib = Path("/run/media/tushita/DATA1/usd_library")

with tempfile.TemporaryDirectory(prefix="comfy_stage_loop_smoke_") as td:
    tmp = Path(td)
    ref_img = tmp / "cyber_forge_ref.png"
    # Synthetic dark moody reference with warm amber highlights
    im = Image.new("RGB", (320, 180), (22, 28, 42))
    for x in range(80, 240):
        for y in range(40, 140):
            im.putpixel((x, y), (218, 132, 48))
    im.save(ref_img)

    # 1. Image analysis
    info = analyze_reference_image(ref_img)
    assert info["width"] == 320 and info["height"] == 180, info
    assert len(info["palette_rgb"]) >= 2, info
    assert info["mood"] in ("dramatic_dark", "high_key", "balanced_cinematic"), info

    # 2. Reference -> Houdini Stage Brief + live library.sqlite RAG picks
    brief = reference_to_stage_brief(
        ref_img,
        prompt="Medieval stone tower with glowing forge light and banners",
        library_root=live_lib if (live_lib / "_index/library.sqlite").is_file() else tmp,
        top_k=4,
    )
    assert brief["ok"] is True, brief
    assert brief["build_spec"]["domain"] in ("sop_hda", "kitbash_packer", "vex_velocity", "solaris_usd"), brief
    if (live_lib / "_index/library.sqlite").is_file():
        assert len(brief["suggested_assets"]) >= 1, brief
        assert all(Path(a["root_usd"]).is_file() for a in brief["suggested_assets"]), brief["suggested_assets"]

    # 3. Karma / Viewport Render -> 3 Silhouette-Locked ComfyUI Look-Dev Ideas (dry-run safe)
    ideas = karma_to_lookdev_ideas(
        ref_img,
        prompt="Ancient fortress keep at dusk",
        out_dir=tmp / "ideas_out",
        dry_run=True,
    )
    assert ideas["ok"] is True, ideas
    assert ideas["gpu_guard"] == "gpu_exclusive_for_comfy"
    assert len(ideas["variants"]) == 3, ideas["variants"]
    assert all(v.get("workflow_payload") and v.get("label") for v in ideas["variants"])
    assert Path(ideas["manifest_path"]).is_file()

print(
    "COMFY_STAGE_LOOP_SMOKE:",
    json.dumps(
        {
            "ok": True,
            "mood": info["mood"],
            "suggested_assets": len(brief["suggested_assets"]),
            "idea_variants": [v["label"] for v in ideas["variants"]],
        }
    ),
)
print("All checks passed!")
PY

echo "PASS: comfy-ref-to-stage-loop"
