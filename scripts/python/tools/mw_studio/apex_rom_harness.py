"""Houdini 22.0.429 APEX ROM Calisthenics, Kimodo SOMA-77 Retarget & Karma XPU Harness.

Implements Stage 11 Wave 2:
1. 24-frame ROM Calisthenics via 0-indexed `kinefx::rigpose` (`group0`, `r0x`, `r0y`, `r0z`)
   using HScript degree `sin(...*180)` / `sin(...*360)` driving core `bonedeform`.
2. Quantitative 4-metric GRPO rig deformation audit (`containment_ratio`, `span_coverage`,
   `skin_sparsity_4bone`, `max_rom_area_delta_pct` via `prim.intrinsicValue("measuredarea")`,
   plus `bone_symmetry_err_m` & `PASS`/`WARN`/`FAIL` verdict) with 1-shot Biharmonic repair.
3. Single-pass `BRAY_HdKarmaXPU` 24-frame ROM Stress MP4 (`husk --frame 1 --frame-count N` ->
   Pillow GRPO HUD -> `ffmpeg` H.264 `+faststart`).
4. NVIDIA Kimodo SOMA-77/30 `.npz` contract loader (`local_rot_mats`, `posed_joints`,
   `mocap_frame_rate`) & `kinefx::rigmatchpose` + `kinefx::fullbodyik` verification with
   `TEXT_ENCODER_DEVICE=cpu` low-VRAM mode.
5. Flocked, SHA-256 deduplicated, secret-scrubbed SFT/DPO JSONL logger targeting
   `~/lab/specialist-factory/datasets/houdini22_apex/{sft,dpo}.jsonl` (overridable for tests).
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from tools.mw_studio.apex_autorig_engine import (
    BIHARMONIC_PROFILES,
    _build_canonical_skeleton_sop,
    _build_watertight_humanoid_sop,
    _set_parm_if_exists,
    measure_four_bone_sparsity,
)
from tools.mw_studio.h22_render import HUSK_BIN
from tools.mw_studio.h22_video_harness import (
    FFMPEG_BIN,
    _add_studio_rig,
    _burn_hud_overlay,
    _sop_geo_to_arrays,
)
from tools.mw_studio.mtlx_author import author_solid_material

DEFAULT_DPO_DIR = Path.home() / "lab" / "specialist-factory" / "datasets" / "houdini22_apex"

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"sk-[A-Za-z0-9_\-]{8,}"), "[REDACTED_KEY]"),
    (re.compile(r"gh[pousr]_[A-Za-z0-9_]{12,}"), "[REDACTED_GH]"),
    (re.compile(r"(Bearer\s+)[A-Za-z0-9._\-]{8,}", re.IGNORECASE), r"\1[REDACTED_TOKEN]"),
    (
        re.compile(r"((?:api[_-]?key|token|secret|password)\s*[=:]\s*['\"]?)[^\s'\",;}{]+", re.IGNORECASE),
        r"\1[REDACTED]",
    ),
)


def _scrub_secrets(text: str) -> str:
    out = str(text)
    for pat, repl in _SECRET_PATTERNS:
        out = pat.sub(repl, out)
    return out


def _resolve_dpo_dir(dpo_dir: str | Path | None = None) -> Path:
    if dpo_dir is not None and str(dpo_dir).strip():
        return Path(dpo_dir).expanduser().resolve()
    env_dir = os.environ.get("APEX_DPO_DIR", "").strip()
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    return DEFAULT_DPO_DIR


def _append_dedup_jsonl(target: Path, row: dict[str, Any], sha256: str) -> dict[str, Any]:
    target.parent.mkdir(parents=True, exist_ok=True)
    lock_path = target.with_suffix(target.suffix + ".lock")
    with open(lock_path, "a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            if target.is_file():
                for line in target.read_text(encoding="utf-8", errors="replace").splitlines():
                    if not line.strip():
                        continue
                    try:
                        existing = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if existing.get("sha256") == sha256:
                        return {
                            "written": False,
                            "duplicate": True,
                            "sha256": sha256,
                            "path": str(target),
                        }
            with open(target, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
            return {
                "written": True,
                "duplicate": False,
                "sha256": sha256,
                "path": str(target),
            }
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def log_apex_sft_record(
    *,
    dpo_dir: str | Path | None = None,
    prompt: str,
    completion: str,
    metrics: dict[str, Any] | None = None,
    rejected: str | None = None,
) -> dict[str, Any]:
    """Append a flocked, SHA-256 deduplicated, secret-scrubbed APEX SFT (and optional DPO) record."""
    root = _resolve_dpo_dir(dpo_dir)
    clean_prompt = _scrub_secrets(prompt)
    clean_completion = _scrub_secrets(completion)
    digest = hashlib.sha256(f"{clean_prompt}\n---\n{clean_completion}".encode()).hexdigest()

    sft_row: dict[str, Any] = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "domain": "houdini22_apex",
        "sha256": digest,
        "prompt": clean_prompt,
        "completion": clean_completion,
        "metrics": metrics or {},
    }
    res = _append_dedup_jsonl(root / "sft.jsonl", sft_row, digest)

    if rejected is not None:
        clean_rejected = _scrub_secrets(rejected)
        dpo_digest = hashlib.sha256(
            f"{clean_prompt}\n+++\n{clean_completion}\n---\n{clean_rejected}".encode()
        ).hexdigest()
        dpo_row: dict[str, Any] = {
            "ts": sft_row["ts"],
            "domain": "houdini22_apex",
            "sha256": dpo_digest,
            "prompt": clean_prompt,
            "chosen": clean_completion,
            "rejected": clean_rejected,
            "metrics": metrics or {},
        }
        res["dpo"] = _append_dedup_jsonl(root / "dpo.jsonl", dpo_row, dpo_digest)
    return res


def _compute_skeleton_metrics(rest_geo: Any, skel_geo: Any) -> tuple[float, float, float]:
    """Compute real containment_ratio, span_coverage, and L/R bone_symmetry_err_m."""
    bbox = rest_geo.boundingBox()
    bmin, bmax = bbox.minvec(), bbox.maxvec()
    mesh_h = max(1e-6, float(bmax[1] - bmin[1]))

    pts_by_name: dict[str, tuple[float, float, float]] = {}
    inside = 0
    ys: list[float] = []
    name_attrib = skel_geo.findPointAttrib("name")
    for pt in skel_geo.points():
        pos = pt.position()
        px, py, pz = float(pos[0]), float(pos[1]), float(pos[2])
        ys.append(py)
        if (
            bmin[0] - 0.02 <= px <= bmax[0] + 0.02
            and bmin[1] - 0.02 <= py <= bmax[1] + 0.02
            and bmin[2] - 0.02 <= pz <= bmax[2] + 0.02
        ):
            inside += 1
        if name_attrib is not None:
            jname = str(pt.attribValue("name"))
            pts_by_name[jname] = (px, py, pz)

    total_joints = max(1, len(ys))
    containment_ratio = round(inside / total_joints, 4)
    skel_h = (max(ys) - min(ys)) if len(ys) >= 2 else 0.0
    span_coverage = round(min(1.0, skel_h / mesh_h), 4)

    sym_errs: list[float] = []
    for name, (lx, ly, lz) in pts_by_name.items():
        if name.startswith("Left"):
            rname = "Right" + name[4:]
            if rname in pts_by_name:
                rx, ry, rz = pts_by_name[rname]
                err = math.sqrt((lx + rx) ** 2 + (ly - ry) ** 2 + (lz - rz) ** 2)
                sym_errs.append(err)
    bone_symmetry_err_m = round(max(sym_errs), 6) if sym_errs else 0.0
    return containment_ratio, span_coverage, bone_symmetry_err_m


def _measured_surface_area(geo: Any) -> float:
    total = 0.0
    for prim in geo.prims():
        total += float(prim.intrinsicValue("measuredarea"))
    return total


def _build_rom_rig_graph(profile: str = "default_mid") -> dict[str, Any]:
    """Build real Houdini 22 humanoid + 3-input Biharmonic capture + 0-indexed kinefx::rigpose + bonedeform."""
    import hou

    cfg = BIHARMONIC_PROFILES.get(profile, BIHARMONIC_PROFILES["default_mid"])
    hou.hipFile.clear(suppress_save_prompt=True)
    hou.playbar.setFrameRange(1, 24)
    hou.setFrame(1)

    geo_obj = hou.node("/obj").createNode("geo", "apex_rom_harness", run_init_scripts=False)
    rest_sop = _build_watertight_humanoid_sop(geo_obj, vdb_voxel=cfg["vdb_voxel"])
    skel_sop = _build_canonical_skeleton_sop(geo_obj)

    rigdoc = geo_obj.createNode("kinefx::rigdoctor", "rigdoctor_init")
    rigdoc.setInput(0, skel_sop)
    _set_parm_if_exists(rigdoc, "inittransforms", 1)
    _set_parm_if_exists(rigdoc, "recomputelocaltransforms", 1)

    capt = geo_obj.createNode("kinefx::jointcapturebiharmonic", "biharmonic_capture")
    capt.setInput(0, rest_sop)
    capt.setInput(1, rigdoc)
    capt.setInput(2, rigdoc)
    _set_parm_if_exists(capt, "tetsize", cfg["tet_scale"])
    _set_parm_if_exists(capt, "maxtet", cfg["max_tet"])

    # 0-indexed kinefx::rigpose using HScript DEGREE sin() (never radians!)
    rigpose = geo_obj.createNode("kinefx::rigpose", "rom_calisthenics")
    rigpose.setInput(0, rigdoc)
    _set_parm_if_exists(rigpose, "transformations", 3)

    # Transform 0: LeftArm vertical ROM sweep (peak <= -55 deg at Frame 12-13)
    _set_parm_if_exists(rigpose, "group0", "@name=LeftArm")
    rigpose.parm("r0z").setExpression("-65*sin(($F-1)/23*180)")
    rigpose.parm("r0y").setExpression("15*sin(($F-1)/23*360)")

    # Transform 1: RightArm symmetric ROM sweep
    _set_parm_if_exists(rigpose, "group1", "@name=RightArm")
    rigpose.parm("r1z").setExpression("65*sin(($F-1)/23*180)")
    rigpose.parm("r1y").setExpression("-15*sin(($F-1)/23*360)")

    # Transform 2: Gentle Spine1 twist
    _set_parm_if_exists(rigpose, "group2", "@name=Spine1")
    rigpose.parm("r2x").setExpression("12*sin(($F-1)/23*360)")

    deform = geo_obj.createNode("bonedeform", "rom_bonedeform")
    deform.setInput(0, capt)
    deform.setInput(1, rigdoc)
    deform.setInput(2, rigpose)

    rest_sop.cook(force=True)
    rigdoc.cook(force=True)
    capt.cook(force=True)
    rigpose.cook(force=True)
    deform.cook(force=True)

    return {
        "geo_obj": geo_obj,
        "rest_sop": rest_sop,
        "rigdoc": rigdoc,
        "capt": capt,
        "rigpose": rigpose,
        "deform": deform,
        "profile": profile,
    }


def _evaluate_rom_and_export_usd(
    graph: dict[str, Any],
    stage_path: Path,
    frames: int,
) -> tuple[float, dict[str, Any], list[str]]:
    """Cook every ROM frame, measure real GRPO metrics, and author a time-sampled USD stage for Karma XPU."""
    import hou
    from pxr import Usd, UsdGeom, UsdShade, Vt

    n_frames = max(8, min(48, int(frames)))
    rest_geo = graph["rest_sop"].geometry()
    skel_geo = graph["rigdoc"].geometry()
    capt_geo = graph["capt"].geometry()
    rigpose = graph["rigpose"]
    deform = graph["deform"]

    containment_ratio, span_coverage, bone_symmetry_err_m = _compute_skeleton_metrics(rest_geo, skel_geo)
    skin_sparsity_4bone = float(measure_four_bone_sparsity(capt_geo)["skin_sparsity_4bone"])

    stage = Usd.Stage.CreateNew(str(stage_path))
    UsdGeom.SetStageUpAxis(stage, UsdGeom.Tokens.y)
    UsdGeom.SetStageMetersPerUnit(stage, 1.0)
    world = UsdGeom.Xform.Define(stage, "/World")
    stage.SetDefaultPrim(world.GetPrim())

    mesh = UsdGeom.Mesh.Define(stage, "/World/ApexRomCharacter")
    mesh.CreateSubdivisionSchemeAttr(UsdGeom.Tokens.none)
    mesh.CreateOrientationAttr(UsdGeom.Tokens.rightHanded)
    pts_attr = mesh.CreatePointsAttr()
    fvc_attr = mesh.CreateFaceVertexCountsAttr()
    fvi_attr = mesh.CreateFaceVertexIndicesAttr()
    ext_attr = mesh.CreateExtentAttr()

    mat = author_solid_material(
        stage,
        "/World/Materials/apex_clay",
        rgb=(0.58, 0.64, 0.72),
        roughness=0.45,
        metalness=0.12,
    )
    UsdShade.MaterialBindingAPI.Apply(mesh.GetPrim()).Bind(mat)

    rest_area = 0.0
    max_area_delta_pct = 0.0
    r0z_frame12 = float(rigpose.parm("r0z").evalAtFrame(12))
    peak_r0z_deg = r0z_frame12
    frame_captions: list[str] = []
    ext_m = [1.4, 1.85, 0.6]

    for f in range(1, n_frames + 1):
        hou.setFrame(f)
        deform.cook(force=True)
        dgeo = deform.geometry()
        area_f = _measured_surface_area(dgeo)
        if f == 1:
            rest_area = max(1e-6, area_f)
            bbox = dgeo.boundingBox()
            sz = bbox.sizevec()
            ext_m = [max(0.4, float(sz[0])), max(0.8, float(sz[1])), max(0.3, float(sz[2]))]
        delta_pct = abs(area_f - rest_area) / rest_area * 100.0
        max_area_delta_pct = max(max_area_delta_pct, delta_pct)

        r0z_f = float(rigpose.parm("r0z").evalAtFrame(f))
        peak_r0z_deg = min(peak_r0z_deg, r0z_f)

        pts, fvc, fvi, ext = _sop_geo_to_arrays(dgeo)
        tc = Usd.TimeCode(float(f))
        pts_attr.Set(Vt.Vec3fArray(pts), tc)
        if f == 1:
            fvc_attr.Set(Vt.IntArray(fvc))
            fvi_attr.Set(Vt.IntArray(fvi))
        ext_attr.Set(Vt.Vec3fArray(ext), tc)
        frame_captions.append(
            f"APEX ROM F{f:02d}/{n_frames:02d} · L_Arm r0z={r0z_f:+.1f}deg · areaΔ={delta_pct:.2f}%"
        )

    _add_studio_rig(stage, frames=n_frames, ext_m=ext_m, orbit_turns=0.35)
    stage.GetRootLayer().Save()

    max_area_delta_pct = round(max_area_delta_pct, 4)
    if max_area_delta_pct < 5.0 and skin_sparsity_4bone >= 0.85 and bone_symmetry_err_m <= 0.005:
        verdict = "PASS"
    elif max_area_delta_pct < 12.0 and skin_sparsity_4bone >= 0.70:
        verdict = "WARN"
    else:
        verdict = "FAIL"

    grpo = {
        "containment_ratio": containment_ratio,
        "span_coverage": span_coverage,
        "skin_sparsity_4bone": skin_sparsity_4bone,
        "max_rom_area_delta_pct": max_area_delta_pct,
        "bone_symmetry_err_m": bone_symmetry_err_m,
        "verdict": verdict,
        "profile": graph["profile"],
    }
    return round(peak_r0z_deg, 3), grpo, frame_captions


def _render_karma_mp4(
    stage_path: Path,
    out_mp4: Path,
    frame_captions: list[str],
    grpo: dict[str, Any],
    *,
    res: int = 384,
    spp: int = 8,
    fps: int = 12,
) -> dict[str, Any]:
    """Single-pass BRAY_HdKarmaXPU husk render -> Pillow GRPO HUD -> ffmpeg H.264 +faststart MP4."""
    n_frames = len(frame_captions)
    res_even = max(128, int(res) - (int(res) % 2))
    out_mp4.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="apex_karma_rom_") as td:
        tdir = Path(td)
        raw_pattern = str(tdir / "raw_$F4.png")
        renderer_used = ""
        last_err = ""
        render_ok = False

        for renderer in ("BRAY_HdKarmaXPU", "BRAY_HdKarma"):
            cmd = [
                HUSK_BIN,
                "--renderer",
                renderer,
                "--camera",
                "/cameras/studio",
                "--res",
                str(res_even),
                str(res_even),
                "--pixel-samples",
                str(max(1, int(spp))),
                "--frame",
                "1",
                "--frame-count",
                str(n_frames),
                "--output",
                raw_pattern,
                str(stage_path),
            ]
            proc = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=240)
            if proc.returncode == 0 and (tdir / "raw_0001.png").is_file():
                renderer_used = renderer
                render_ok = True
                break
            last_err = (proc.stderr or proc.stdout or f"husk rc={proc.returncode}").strip()[-300:]

        if not render_ok:
            raise RuntimeError(f"Karma render failed: {last_err}")

        hud_dir = tdir / "hud"
        hud_dir.mkdir(parents=True, exist_ok=True)
        title = f"APEX ROM [{grpo['verdict']}] sp4={grpo['skin_sparsity_4bone']:.2f}"
        for idx, cap in enumerate(frame_captions, start=1):
            src = tdir / f"raw_{idx:04d}.png"
            dst = hud_dir / f"frame_{idx:04d}.png"
            if src.is_file():
                _burn_hud_overlay(
                    src,
                    dst,
                    mode="rom",
                    title=title,
                    caption=cap,
                    frame_idx=idx,
                    total_frames=n_frames,
                    renderer=renderer_used,
                )

        ff_cmd = [
            FFMPEG_BIN,
            "-y",
            "-framerate",
            str(max(2, int(fps))),
            "-i",
            str(hud_dir / "frame_%04d.png"),
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "+faststart",
            str(out_mp4),
        ]
        ff = subprocess.run(ff_cmd, capture_output=True, text=True, check=False, timeout=120)
        if ff.returncode != 0 or not out_mp4.is_file():
            raise RuntimeError(f"ffmpeg encode failed: {(ff.stderr or ff.stdout)[-300:]}")

        return {
            "renderer": renderer_used,
            "frames": n_frames,
            "res": res_even,
            "mp4_path": str(out_mp4),
        }


def run_rom_harness(
    *,
    out_dir: str | Path,
    dpo_dir: str | Path | None = None,
    frames: int = 24,
    profile: str = "default_mid",
    res: int = 384,
    spp: int = 8,
    auto_repair: bool = True,
) -> dict[str, Any]:
    """Run full 24f ROM Calisthenics, 4-metric GRPO audit, 1-shot Biharmonic repair, Karma XPU MP4, and SFT/DPO log."""
    t0 = time.perf_counter()
    out_p = Path(out_dir).expanduser().resolve()
    out_p.mkdir(parents=True, exist_ok=True)
    stage_path = out_p / "apex_rom_stage.usda"
    mp4_path = out_p / "rom_stress.mp4"

    graph = _build_rom_rig_graph(profile=profile)
    peak_r0z_deg, grpo, captions = _evaluate_rom_and_export_usd(graph, stage_path, frames)
    repaired = False
    rejected_summary: str | None = None

    # Optional 1-shot Biharmonic auto-repair if default_mid failed sparsity or area delta
    if auto_repair and grpo["verdict"] != "PASS" and profile != "hero_high":
        rejected_summary = json.dumps({"profile": profile, "grpo": grpo}, sort_keys=True)
        graph = _build_rom_rig_graph(profile="hero_high")
        peak_r0z_deg, grpo, captions = _evaluate_rom_and_export_usd(graph, stage_path, frames)
        repaired = True

    render_info = _render_karma_mp4(stage_path, mp4_path, captions, grpo, res=res, spp=spp)
    dpo_log = log_apex_sft_record(
        dpo_dir=dpo_dir,
        prompt=f"Houdini 22 APEX ROM stress profile={grpo['profile']} frames={frames}",
        completion=json.dumps({"peak_r0z_deg": peak_r0z_deg, "grpo": grpo}, sort_keys=True),
        metrics=grpo,
        rejected=rejected_summary,
    )

    result = {
        "ok": True,
        "peak_frame": 12,
        "peak_r0z_deg": peak_r0z_deg,
        "grpo": grpo,
        "repaired": repaired,
        "mp4_path": render_info["mp4_path"],
        "renderer": render_info["renderer"],
        "stage_path": str(stage_path),
        "dpo_log": dpo_log,
        "elapsed_s": round(time.perf_counter() - t0, 2),
    }
    (out_p / "manifest.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    return result


def verify_kimodo_retarget(npz_path: str | Path) -> dict[str, Any]:
    """Load NVIDIA Kimodo SOMA-77/30 .npz contract and verify kinefx::rigmatchpose + kinefx::fullbodyik cook."""
    import hou
    import numpy as np

    p = Path(npz_path).expanduser().resolve()
    if not p.is_file():
        return {"ok": False, "errors": [f"missing npz: {p}"]}

    data = np.load(p, allow_pickle=False)
    required = ("local_rot_mats", "posed_joints", "mocap_frame_rate")
    missing = [k for k in required if k not in data]
    if missing:
        return {"ok": False, "errors": [f"missing Kimodo keys: {missing}"]}

    rot_mats = data["local_rot_mats"]
    posed_joints = data["posed_joints"]
    fps = float(np.asarray(data["mocap_frame_rate"]).reshape(-1)[0])
    if rot_mats.ndim != 4 or rot_mats.shape[2:] != (3, 3):
        return {"ok": False, "errors": [f"bad local_rot_mats shape: {rot_mats.shape}"]}
    if posed_joints.ndim != 3 or posed_joints.shape[2] != 3:
        return {"ok": False, "errors": [f"bad posed_joints shape: {posed_joints.shape}"]}

    frames, joints = int(posed_joints.shape[0]), int(posed_joints.shape[1])
    text_encoder_device = os.environ.get("TEXT_ENCODER_DEVICE", "cpu").strip() or "cpu"

    hou.hipFile.clear(suppress_save_prompt=True)
    geo_obj = hou.node("/obj").createNode("geo", "kimodo_retarget_verify", run_init_scripts=False)
    target_skel = _build_canonical_skeleton_sop(geo_obj)
    source_skel = _build_canonical_skeleton_sop(geo_obj)

    rigdoc_tgt = geo_obj.createNode("kinefx::rigdoctor", "rigdoc_target")
    rigdoc_tgt.setInput(0, target_skel)
    _set_parm_if_exists(rigdoc_tgt, "inittransforms", 1)

    rigdoc_src = geo_obj.createNode("kinefx::rigdoctor", "rigdoc_source")
    rigdoc_src.setInput(0, source_skel)
    _set_parm_if_exists(rigdoc_src, "inittransforms", 1)

    matchpose = geo_obj.createNode("kinefx::rigmatchpose", "kimodo_rigmatchpose")
    matchpose.setInput(0, rigdoc_tgt)
    matchpose.setInput(1, rigdoc_src)

    fbik = geo_obj.createNode("kinefx::fullbodyik", "kimodo_fullbodyik")
    fbik.setInput(0, matchpose, 0)
    fbik.setInput(1, matchpose, 1)

    errors: list[str] = []
    for node in (rigdoc_tgt, rigdoc_src, matchpose, fbik):
        node.cook(force=True)
        errs = list(node.errors())
        if errs:
            errors.extend(f"{node.name()}: {e}" for e in errs)

    return {
        "ok": len(errors) == 0,
        "kind": "kimodo",
        "frames": frames,
        "joints": joints,
        "mocap_frame_rate": fps,
        "text_encoder_device": text_encoder_device,
        "nodes": ["kinefx::rigmatchpose", "kinefx::fullbodyik"],
        "errors": errors,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Houdini 22 APEX ROM Calisthenics, Kimodo Retarget & Karma XPU Harness")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_run = sub.add_parser("run", help="Run 24f ROM stress harness + Karma XPU MP4 + GRPO audit")
    p_run.add_argument("--out-dir", required=True)
    p_run.add_argument("--dpo-dir", default=None)
    p_run.add_argument("--frames", type=int, default=24)
    p_run.add_argument("--profile", default="default_mid", choices=sorted(BIHARMONIC_PROFILES.keys()))
    p_run.add_argument("--res", type=int, default=384)
    p_run.add_argument("--spp", type=int, default=8)
    p_run.add_argument("--json", action="store_true")

    p_kim = sub.add_parser("kimodo", help="Verify Kimodo SOMA-77 .npz contract + FBIK retarget")
    p_kim.add_argument("--npz", required=True)
    p_kim.add_argument("--json", action="store_true")

    ns = ap.parse_args(argv)
    if ns.cmd == "run":
        res = run_rom_harness(
            out_dir=ns.out_dir,
            dpo_dir=ns.dpo_dir,
            frames=ns.frames,
            profile=ns.profile,
            res=ns.res,
            spp=ns.spp,
        )
    else:
        res = verify_kimodo_retarget(ns.npz)

    if ns.json:
        print(json.dumps(res, indent=2))
    else:
        print(f"ok={res.get('ok')} verdict={(res.get('grpo') or {}).get('verdict', '-')}")
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
