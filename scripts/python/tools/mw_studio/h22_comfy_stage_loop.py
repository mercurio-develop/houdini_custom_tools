"""Bidirectional ComfyUI Reference <-> Houdini 22 Stage & Look-Dev Idea Loop.

Reuses the RTX 4080 SUPER single-GPU guard (`tools.mw_studio.comfy_client.gpu_exclusive_for_comfy`) so
ComfyUI workflows never collide with Ollama or `mw-sharing-lora`:
1. Reference -> Houdini Stage Brief: analyzes any dropped or Z-Image-Turbo generated
   reference image (palette, contrast, temperature, lighting mood) + searches `library.sqlite`
   for matching OpenUSD `@Asset` items and emits an executable `h22_agent_sandbox` spec.
2. Houdini Viewport / Karma -> 3 Look-Dev Ideas: builds 3 silhouette-locked ComfyUI edit
   variations (`Warm Golden Sunset`, `Cyberpunk Rim Neon`, `Overcast Atmospheric Fog`)
   for rapid lighting/material/FX look-dev iteration back into Houdini 22.
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
from pathlib import Path
from typing import Any

from PIL import Image

from tools.mw_studio.comfy_client import (
    DEFAULT_COMFY_URL,
    gpu_exclusive_for_comfy,
    is_comfy_alive,
    query_gpu_vram_mib,
    run_edit_workflow,
)
from tools.mw_studio.job_runner import DEFAULT_LIBRARY_ROOT

LOOKDEV_IDEA_PRESETS: tuple[dict[str, Any], ...] = (
    {
        "id": "golden_sunset",
        "label": "Warm Golden Sunset",
        "prompt_suffix": "golden hour raking low sunlight, warm amber rim highlights, cool blue-slate shadow fill, photorealistic filmic grading, preserve exact 3D silhouette",
        "denoise": 0.42,
        "seed": 101,
    },
    {
        "id": "cyber_neon_rim",
        "label": "Cyberpunk Rim Neon",
        "prompt_suffix": "nighttime rain-slicked reflections, cyan and magenta rim lighting, volumetric mist, crisp industrial speculars, preserve exact 3D silhouette",
        "denoise": 0.46,
        "seed": 202,
    },
    {
        "id": "overcast_atmosphere",
        "label": "Overcast Atmospheric Fog",
        "prompt_suffix": "soft diffused overcast sky, subtle atmospheric depth fog, damp weathered stone and metal roughness contrast, preserve exact 3D silhouette",
        "denoise": 0.38,
        "seed": 303,
    },
)

STOP_WORDS = {
    "the", "and", "with", "for", "from", "into", "this", "that", "build", "make",
    "create", "stage", "scene", "houdini", "idea", "generate", "using", "like", "very",
}


def analyze_reference_image(image_path: str | Path) -> dict[str, Any]:
    """Extract palette, luminance, contrast, temperature, and lighting mood from a reference image."""
    p = Path(image_path).resolve()
    if not p.is_file():
        raise FileNotFoundError(f"Reference image not found: {p}")

    with Image.open(p) as raw:
        w, h = raw.size
        im = raw.convert("RGB")
        small = im.resize((96, 96), Image.Resampling.BILINEAR)
        pixels = list(small.getdata())

    lums = [0.2126 * r + 0.7152 * g + 0.0722 * b for r, g, b in pixels]
    mean_lum = sum(lums) / max(1, len(lums))
    var_lum = sum((x - mean_lum) ** 2 for x in lums) / max(1, len(lums))
    contrast = var_lum ** 0.5

    mean_r = sum(r for r, _, _ in pixels) / max(1, len(pixels))
    mean_b = sum(b for _, _, b in pixels) / max(1, len(pixels))
    temperature = "warm" if mean_r > mean_b + 12 else ("cool" if mean_b > mean_r + 12 else "neutral")

    if mean_lum < 95:
        mood = "dramatic_dark"
    elif mean_lum > 175:
        mood = "high_key"
    else:
        mood = "balanced_cinematic"

    # Quantize to 4 dominant palette swatches
    q = small.quantize(colors=4, method=Image.Quantize.MEDIANCUT).convert("RGB")
    colors = q.getcolors(maxcolors=16) or []
    colors.sort(key=lambda pair: pair[0], reverse=True)
    palette_rgb = [list(rgb) for _cnt, rgb in colors[:4]]
    if len(palette_rgb) < 2:
        palette_rgb = [[int(mean_r), int(mean_lum), int(mean_b)], [40, 44, 52]]

    return {
        "image_path": str(p),
        "width": w,
        "height": h,
        "aspect": round(w / max(1, h), 3),
        "mean_luminance": round(mean_lum, 2),
        "contrast": round(contrast, 2),
        "temperature": temperature,
        "mood": mood,
        "palette_rgb": palette_rgb,
    }


def search_vault_assets_for_brief(
    library_root: str | Path,
    prompt: str,
    *,
    top_k: int = 6,
) -> list[dict[str, Any]]:
    """Query `library.sqlite` for matching OpenUSD `@Asset` items whose `root_usd` exists on disk."""
    db_p = Path(library_root).resolve() / "_index" / "library.sqlite"
    if not db_p.is_file():
        return []

    tokens = [
        t
        for t in re.findall(r"[a-z0-9]+", str(prompt or "").lower())
        if len(t) >= 3 and t not in STOP_WORDS
    ][:8]

    try:
        con = sqlite3.connect(str(db_p))
        con.row_factory = sqlite3.Row
        rows = con.execute(
            "SELECT asset_id, collection, category, name, root_usd, thumb_png, canonical_name, what_it_is FROM assets WHERE root_usd != '' LIMIT 6000"
        ).fetchall()
        con.close()
    except Exception:  # noqa: BLE001
        return []

    scored: list[tuple[int, dict[str, Any]]] = []
    for r in rows:
        hay = f"{r['collection']} {r['category']} {r['name']} {r['canonical_name'] or ''} {r['what_it_is'] or ''}".lower()
        score = sum(2 if t in r["name"].lower() else 1 for t in tokens if t in hay)
        if score <= 0 and tokens:
            continue
        usd_p = Path(str(r["root_usd"]))
        if not usd_p.is_file():
            continue
        scored.append(
            (
                score,
                {
                    "asset_id": r["asset_id"],
                    "collection": r["collection"],
                    "category": r["category"],
                    "name": r["name"],
                    "root_usd": str(usd_p),
                    "thumb_png": str(r["thumb_png"] or ""),
                    "score": score,
                },
            )
        )

    scored.sort(key=lambda pair: (-pair[0], pair[1]["asset_id"]))
    return [item for _s, item in scored[: max(1, int(top_k))]]


def _choose_domain_from_prompt(prompt: str) -> tuple[str, str]:
    low = str(prompt or "").lower()
    if any(k in low for k in ("swirl", "vortex", "tornado", "crown", "tendril", "orbital", "velocity", "pyro", "smoke", "fluid")):
        preset = "swirl"
        for p in ("crown", "tendril", "orbital", "swirl"):
            if p in low:
                preset = p
                break
        return "vex_velocity", preset
    if any(k in low for k in ("wall", "brick", "masonry", "pack", "facade", "district", "fortress")):
        return "kitbash_packer", "swirl"
    return "sop_hda", "swirl"


def reference_to_stage_brief(
    image_path: str | Path,
    *,
    prompt: str,
    library_root: str | Path = DEFAULT_LIBRARY_ROOT,
    top_k: int = 6,
) -> dict[str, Any]:
    """Turn a reference image + prompt into a grounded Houdini 22 stage/HDA build brief + `@Asset` picks."""
    analysis = analyze_reference_image(image_path)
    suggested = search_vault_assets_for_brief(library_root, prompt, top_k=top_k)
    domain, vel_preset = _choose_domain_from_prompt(prompt)

    lighting_rig = {
        "dramatic_dark": {"key_intensity": 4.2, "dome_exposure": -0.6, "kelvin": "3200K"},
        "high_key": {"key_intensity": 2.6, "dome_exposure": 0.4, "kelvin": "5600K"},
        "balanced_cinematic": {"key_intensity": 3.5, "dome_exposure": 0.0, "kelvin": "5600K"},
    }[analysis["mood"]]

    return {
        "ok": True,
        "reference": analysis,
        "suggested_assets": suggested,
        "lighting_rig": lighting_rig,
        "build_spec": {
            "domain": domain,
            "velocity_preset": vel_preset,
            "hda_name": "mw_ref_stage_asset",
            "prompt": prompt,
            "asset_mentions": [a["asset_id"] for a in suggested[:4]],
            "mood": analysis["mood"],
            "temperature": analysis["temperature"],
            "palette_rgb": analysis["palette_rgb"],
        },
    }


def karma_to_lookdev_ideas(
    render_png: str | Path,
    *,
    prompt: str,
    out_dir: str | Path,
    dry_run: bool = False,
    comfy_url: str = DEFAULT_COMFY_URL,
) -> dict[str, Any]:
    """Generate 3 silhouette-locked ComfyUI look-dev variations from a Houdini viewport or Karma render."""
    src = Path(render_png).resolve()
    if not src.is_file():
        raise FileNotFoundError(f"Render image not found: {src}")

    out_root = Path(out_dir).resolve()
    out_root.mkdir(parents=True, exist_ok=True)

    variants: list[dict[str, Any]] = []
    live_comfy = (not dry_run) and is_comfy_alive(comfy_url)

    for preset in LOOKDEV_IDEA_PRESETS:
        full_prompt = f"{prompt.strip()}, {preset['prompt_suffix']}".strip(", ")
        payload = {
            "engine": "qwen_image_edit_silhouette_locked",
            "source_render": str(src),
            "prompt": full_prompt,
            "denoise": preset["denoise"],
            "seed": preset["seed"],
            "silhouette_lock": True,
        }
        entry: dict[str, Any] = {
            "id": preset["id"],
            "label": preset["label"],
            "prompt": full_prompt,
            "denoise": preset["denoise"],
            "seed": preset["seed"],
            "workflow_payload": payload,
            "output_png": "",
            "status": "planned_dry_run" if dry_run else ("queued" if live_comfy else "comfy_offline_dry_run"),
        }
        variants.append(entry)

    if live_comfy:
        with gpu_exclusive_for_comfy(comfy_url=comfy_url):
            for entry in variants:
                out_png = out_root / f"idea_{entry['id']}.png"
                try:
                    res = run_edit_workflow(
                        [src],
                        prompt=entry["prompt"],
                        out_path=out_png,
                        seed=int(entry["seed"]),
                        base_url=comfy_url,
                    )
                    if res and out_png.is_file():
                        entry["output_png"] = str(out_png)
                        entry["status"] = "rendered"
                except Exception as exc:  # noqa: BLE001
                    entry["status"] = f"error: {exc}"

    manifest_path = out_root / "lookdev_ideas_manifest.json"
    doc = {
        "ok": True,
        "gpu_guard": "gpu_exclusive_for_comfy",
        "source_render": str(src),
        "prompt": prompt,
        "dry_run": bool(dry_run or not live_comfy),
        "comfy_alive": bool(is_comfy_alive(comfy_url)) if not dry_run else False,
        "variants": variants,
        "manifest_path": str(manifest_path),
    }
    manifest_path.write_text(json.dumps(doc, indent=2), encoding="utf-8")
    return doc


def comfy_loop_status(comfy_url: str = DEFAULT_COMFY_URL) -> dict[str, Any]:
    return {
        "ok": True,
        "comfy_url": comfy_url,
        "comfy_alive": is_comfy_alive(comfy_url),
        "vram": query_gpu_vram_mib(),
        "gpu_guard": "gpu_exclusive_for_comfy",
        "lookdev_presets": [{"id": p["id"], "label": p["label"]} for p in LOOKDEV_IDEA_PRESETS],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Bidirectional ComfyUI <-> Houdini 22 Stage & Look-Dev Idea Loop")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status", help="Check ComfyUI + RTX 4080S VRAM status")

    p_ref = sub.add_parser("ref-to-stage", help="Analyze reference image + find @Assets + emit H22 stage brief")
    p_ref.add_argument("--image", required=True)
    p_ref.add_argument("--prompt", required=True)
    p_ref.add_argument("--library", default=str(DEFAULT_LIBRARY_ROOT))
    p_ref.add_argument("--top-k", type=int, default=6)

    p_ideas = sub.add_parser("karma-to-ideas", help="Build 3 silhouette-locked ComfyUI look-dev ideas from a render")
    p_ideas.add_argument("--render", required=True)
    p_ideas.add_argument("--prompt", required=True)
    p_ideas.add_argument("--out-dir", required=True)
    p_ideas.add_argument("--dry-run", action="store_true", default=False)

    args = parser.parse_args(argv)
    if args.cmd == "status":
        print(json.dumps(comfy_loop_status(), indent=2))
        return 0
    if args.cmd == "ref-to-stage":
        print(json.dumps(reference_to_stage_brief(args.image, prompt=args.prompt, library_root=args.library, top_k=args.top_k), indent=2))
        return 0
    if args.cmd == "karma-to-ideas":
        print(json.dumps(karma_to_lookdev_ideas(args.render, prompt=args.prompt, out_dir=args.out_dir, dry_run=args.dry_run), indent=2))
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
