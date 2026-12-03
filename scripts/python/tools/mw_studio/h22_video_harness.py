"""Houdini 22 Visual Video Harness (Karma XPU -> Pillow HUD -> H.264 MP4).

Renders real multi-frame Houdini 22.0.429 Karma XPU visual verification videos so directors
can watch every generated asset, HDA parameter sweep, VEX simulation, or multi-step build live:

Modes:
- `sweep` (default): Fast 360-degree Turntable + live HDA Parameter Sweep (~12-18s at 24f)
- `sim`: 1-click VEX velocity / particle-debris motion simulation (default 48 frames)
- `timelapse`: Step-by-step procedural network build timelapse with labeled chapter banners
"""

from __future__ import annotations

import argparse
import json
import math
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

from tools.mw_studio.h22_creative_presets import (
    VELOCITY_PRESETS,
    build_parametric_monolith_subnet,
    build_procedural_packer,
    build_velocity_field_sop,
)
from tools.mw_studio.h22_render import HUSK_BIN, _compute_extents_m
from tools.mw_studio.mtlx_author import (
    PbrMaterialSpec,
    author_pbr_material,
    author_solid_material,
)

FFMPEG_BIN = shutil.which("ffmpeg") or "/usr/bin/ffmpeg"


def _sop_geo_to_arrays(sop_geo: Any) -> tuple[list[Any], list[int], list[int], list[Any]]:
    from pxr import Gf

    pts = [Gf.Vec3f(float(p.position()[0]), float(p.position()[1]), float(p.position()[2])) for p in sop_geo.points()]
    fvc: list[int] = []
    fvi: list[int] = []
    for prim in sop_geo.prims():
        verts = prim.vertices()
        if len(verts) < 3:
            continue
        fvc.append(len(verts))
        for v in verts:
            fvi.append(v.point().number())
    if pts:
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        zs = [p[2] for p in pts]
        ext = [Gf.Vec3f(min(xs), min(ys), min(zs)), Gf.Vec3f(max(xs), max(ys), max(zs))]
    else:
        ext = [Gf.Vec3f(-0.5, 0.0, -0.5), Gf.Vec3f(0.5, 1.0, 0.5)]
    return pts, fvc, fvi, ext


def _add_studio_rig(
    stage: Any,
    *,
    frames: int,
    ext_m: list[float],
    orbit_turns: float = 1.0,
) -> None:
    from pxr import Gf, Usd, UsdGeom, UsdLux, UsdShade, Vt

    stage.SetStartTimeCode(1.0)
    stage.SetEndTimeCode(float(frames))
    stage.SetTimeCodesPerSecond(24.0)

    rad = max(0.5 * math.sqrt(ext_m[0] ** 2 + ext_m[1] ** 2 + ext_m[2] ** 2), 0.35)
    cy = max(ext_m[1] * 0.45, 0.25)
    dist = rad * 2.65

    # Studio Matte Ground
    g = UsdGeom.Mesh.Define(stage, "/World/Ground")
    gs = rad * 10.0
    g.CreatePointsAttr(
        Vt.Vec3fArray(
            [
                Gf.Vec3f(-gs, -0.005, -gs),
                Gf.Vec3f(gs, -0.005, -gs),
                Gf.Vec3f(gs, -0.005, gs),
                Gf.Vec3f(-gs, -0.005, gs),
            ]
        )
    )
    g.CreateFaceVertexCountsAttr(Vt.IntArray([4]))
    g.CreateFaceVertexIndicesAttr(Vt.IntArray([0, 1, 2, 3]))
    gm = author_solid_material(stage, "/World/GroundMat", rgb=(0.14, 0.15, 0.17), roughness=0.82, metalness=0.0)
    UsdShade.MaterialBindingAPI.Apply(g.GetPrim()).Bind(gm)

    # Neutral Three-Point + Dome Look-Dev Rig
    dome = UsdLux.DomeLight.Define(stage, "/lights/dome")
    dome.CreateIntensityAttr(1.15)
    dome.CreateColorAttr(Gf.Vec3f(0.86, 0.91, 1.0))

    key = UsdLux.DistantLight.Define(stage, "/lights/key")
    key.CreateIntensityAttr(3.6)
    key.CreateColorAttr(Gf.Vec3f(1.0, 0.93, 0.84))
    key.AddRotateXYZOp().Set(Gf.Vec3f(-34.0, 42.0, 0.0))

    rim = UsdLux.DistantLight.Define(stage, "/lights/rim")
    rim.CreateIntensityAttr(1.4)
    rim.CreateColorAttr(Gf.Vec3f(0.68, 0.82, 1.0))
    rim.AddRotateXYZOp().Set(Gf.Vec3f(-22.0, -138.0, 0.0))

    # 360-Degree Orbiting Camera
    cam = UsdGeom.Camera.Define(stage, "/cameras/studio")
    cam.CreateFocalLengthAttr(50.0)
    cam.CreateHorizontalApertureAttr(36.0)
    cam.CreateVerticalApertureAttr(36.0)
    cam.CreateClippingRangeAttr(Gf.Vec2f(max(0.01, dist * 0.01), max(500.0, dist * 25.0)))
    xform_op = cam.AddTransformOp()

    denom = max(1, frames)
    for f in range(1, frames + 1):
        ang = (2.0 * math.pi * orbit_turns * (f - 1)) / denom + (math.pi * 0.25)
        eye = Gf.Vec3d(math.cos(ang) * dist, cy + dist * 0.42, math.sin(ang) * dist)
        vm = Gf.Matrix4d().SetLookAt(eye, Gf.Vec3d(0.0, cy, 0.0), Gf.Vec3d(0.0, 1.0, 0.0))
        xform_op.Set(vm.GetInverse(), Usd.TimeCode(float(f)))


def _build_sweep_stage(
    stage_path: Path,
    *,
    frames: int,
    usd_path: Path | None,
    sweep_range: tuple[float, float],
) -> tuple[list[str], list[dict[str, Any]]]:
    """Author a time-sampled USD stage for 360 turntable + live HDA parameter sweep."""
    from pxr import Usd, UsdGeom, UsdShade, Vt

    stage = Usd.Stage.CreateNew(str(stage_path))
    UsdGeom.SetStageUpAxis(stage, UsdGeom.Tokens.y)
    UsdGeom.SetStageMetersPerUnit(stage, 1.0)
    world = UsdGeom.Xform.Define(stage, "/World")
    stage.SetDefaultPrim(world.GetPrim())

    frame_captions: list[str] = []
    chapters: list[dict[str, Any]] = []

    if usd_path is not None and usd_path.is_file():
        ext_m = _compute_extents_m(usd_path)
        ax = UsdGeom.Xform.Define(stage, "/World/Asset")
        ax.GetPrim().GetReferences().AddReference(str(usd_path.resolve()))
        _add_studio_rig(stage, frames=frames, ext_m=ext_m, orbit_turns=1.0)
        for f in range(1, frames + 1):
            deg = round(360.0 * (f - 1) / max(1, frames))
            frame_captions.append(f"360 Turntable · {usd_path.stem} · angle={deg} deg")
        mid = max(2, frames // 2)
        chapters = [
            {"label": "Front / 3/4 Look-Dev", "start_frame": 1, "end_frame": mid},
            {"label": "Rear / Rim Silhouette", "start_frame": mid + 1, "end_frame": frames},
        ]
        stage.GetRootLayer().Save()
        return frame_captions, chapters

    # Live Houdini 22 Parametric HDA Sweep (total_height + base_width animate smoothly while camera orbits 360)
    import hou

    hou.hipFile.clear(suppress_save_prompt=True)
    h_lo, h_hi = float(sweep_range[0]), float(sweep_range[1])

    geo = hou.node("/obj").createNode("geo", "hda_sweep_rig", run_init_scripts=False)
    sub, parms_spec = build_parametric_monolith_subnet(geo, "stepped_monolith")
    ptg = sub.parmTemplateGroup()
    for pname, pmeta in parms_spec.items():
        if ptg.find(pname) is None:
            ptg.append(
                hou.FloatParmTemplate(
                    pname,
                    str(pmeta["label"]),
                    1,
                    default_value=(float(pmeta["default"]),),
                    min=float(pmeta["min"]),
                    max=float(pmeta["max"]),
                )
            )
    sub.setParmTemplateGroup(ptg)
    out_node = sub.node("OUT")

    mesh = UsdGeom.Mesh.Define(stage, "/World/HdaSweepAsset")
    mesh.CreateSubdivisionSchemeAttr(UsdGeom.Tokens.none)
    mesh.CreateOrientationAttr(UsdGeom.Tokens.rightHanded)
    pts_attr = mesh.CreatePointsAttr()
    fvc_attr = mesh.CreateFaceVertexCountsAttr()
    fvi_attr = mesh.CreateFaceVertexIndicesAttr()
    ext_attr = mesh.CreateExtentAttr()

    mat = author_pbr_material(
        stage,
        "/World/Materials/hda_stone",
        PbrMaterialSpec(
            name="hda_stone",
            fallback_rgb=(0.64, 0.59, 0.52),
            roughness_default=0.46,
            metalness_default=0.0,
        ),
    )
    UsdShade.MaterialBindingAPI.Apply(mesh.GetPrim()).Bind(mat)

    max_ext = [2.2, max(2.4, h_hi), 2.2]
    try:
        for f in range(1, frames + 1):
            t = (f - 1) / max(1, frames - 1)
            wave = math.sin(t * math.pi)
            h_val = round(h_lo + (h_hi - h_lo) * (0.20 + 0.80 * wave), 2)
            w_val = round(1.4 + 1.0 * (0.5 + 0.5 * math.cos(t * math.pi * 2.0)), 2)

            sub.parm("total_height").set(h_val)
            sub.parm("base_width").set(w_val)
            sop_geo = out_node.geometry()
            pts, fvc, fvi, ext = _sop_geo_to_arrays(sop_geo)
            tc = Usd.TimeCode(float(f))
            pts_attr.Set(Vt.Vec3fArray(pts), tc)
            fvc_attr.Set(Vt.IntArray(fvc), tc)
            fvi_attr.Set(Vt.IntArray(fvi), tc)
            ext_attr.Set(Vt.Vec3fArray(ext), tc)

            dx = float(ext[1][0] - ext[0][0])
            dy = float(ext[1][1] - ext[0][1])
            dz = float(ext[1][2] - ext[0][2])
            max_ext = [max(max_ext[0], dx), max(max_ext[1], dy), max(max_ext[2], dz)]

            deg = round(360.0 * (f - 1) / max(1, frames))
            frame_captions.append(f"HDA Sweep · height={h_val:.2f}m · width={w_val:.2f}m · orbit={deg} deg")
    finally:
        geo.destroy()

    _add_studio_rig(stage, frames=frames, ext_m=max_ext, orbit_turns=1.0)
    c1 = max(1, frames // 3)
    c2 = max(c1 + 1, (2 * frames) // 3)
    chapters = [
        {"label": f"Low Spec ({h_lo:.1f}m)", "start_frame": 1, "end_frame": c1},
        {"label": f"Peak HDA Sweep ({h_hi:.1f}m)", "start_frame": c1 + 1, "end_frame": c2},
        {"label": "Hero Settle & Rear Orbit", "start_frame": c2 + 1, "end_frame": frames},
    ]
    stage.GetRootLayer().Save()
    return frame_captions, chapters


def _build_sim_stage(
    stage_path: Path,
    *,
    frames: int,
    velocity_preset: str,
) -> tuple[list[str], list[dict[str, Any]]]:
    """Author a real Houdini 22 VEX velocity-advected debris/trail simulation stage."""
    import hou
    from pxr import Gf, Usd, UsdGeom, UsdShade, Vt

    hou.hipFile.clear(suppress_save_prompt=True)
    preset = velocity_preset if velocity_preset in VELOCITY_PRESETS else "swirl"
    v_res = build_velocity_field_sop(preset, strength=2.4, freq=1.6, lift=1.2, keep_network=True)

    # Extract initial emitter points & VEX velocities directly from Houdini 22
    v_geo_node = hou.node(v_res["node_path"])
    src_geo = v_geo_node.node("OUT_VEL").geometry()
    v_attr = src_geo.findPointAttrib("v")
    particles: list[list[float]] = []
    velocities: list[list[float]] = []
    pts_list = list(src_geo.points())
    stride = max(1, len(pts_list) // 48)
    for pt in pts_list[::stride][:48]:
        pos = pt.position()
        vel = pt.attribValue(v_attr) if v_attr is not None else (0.0, 1.0, 0.0)
        particles.append([float(pos[0]), float(pos[1]) + 1.1, float(pos[2])])
        velocities.append([float(vel[0]), float(vel[1]), float(vel[2])])
    v_geo_node.destroy()

    stage = Usd.Stage.CreateNew(str(stage_path))
    UsdGeom.SetStageUpAxis(stage, UsdGeom.Tokens.y)
    UsdGeom.SetStageMetersPerUnit(stage, 1.0)
    world = UsdGeom.Xform.Define(stage, "/World")
    stage.SetDefaultPrim(world.GetPrim())

    # Author animated multi-cube mesh representing advected VEX particles
    mesh = UsdGeom.Mesh.Define(stage, "/World/VexSimParticles")
    mesh.CreateSubdivisionSchemeAttr(UsdGeom.Tokens.none)
    mesh.CreateOrientationAttr(UsdGeom.Tokens.rightHanded)
    pts_attr = mesh.CreatePointsAttr()
    fvc_attr = mesh.CreateFaceVertexCountsAttr()
    fvi_attr = mesh.CreateFaceVertexIndicesAttr()
    ext_attr = mesh.CreateExtentAttr()

    cube_offsets = (
        (-1, -1, -1), (1, -1, -1), (1, 1, -1), (-1, 1, -1),
        (-1, -1, 1), (1, -1, 1), (1, 1, 1), (-1, 1, 1),
    )
    cube_faces = (
        (0, 3, 2, 1), (4, 5, 6, 7), (0, 1, 5, 4),
        (2, 3, 7, 6), (0, 4, 7, 3), (1, 2, 6, 5),
    )

    fvc_const: list[int] = []
    fvi_const: list[int] = []
    for idx in range(len(particles)):
        base = idx * 8
        for face in cube_faces:
            fvc_const.append(4)
            fvi_const.extend(base + vi for vi in face)
    fvc_attr.Set(Vt.IntArray(fvc_const))
    fvi_attr.Set(Vt.IntArray(fvi_const))

    mat = author_pbr_material(
        stage,
        "/World/Materials/vex_sim_mat",
        PbrMaterialSpec(
            name="vex_sim_mat",
            fallback_rgb=(0.24, 0.68, 0.86),
            roughness_default=0.35,
            metalness_default=0.0,
        ),
    )
    UsdShade.MaterialBindingAPI.Apply(mesh.GetPrim()).Bind(mat)

    dt = 0.045
    frame_captions: list[str] = []
    cur = [list(p) for p in particles]
    vel = [list(v) for v in velocities]
    half = 0.085

    for f in range(1, frames + 1):
        frame_pts: list[Any] = []
        for idx in range(len(cur)):
            px, py, pz = cur[idx]
            vx, vy, vz = vel[idx]
            for ox, oy, oz in cube_offsets:
                frame_pts.append(Gf.Vec3f(px + ox * half, max(0.02, py + oy * half), pz + oz * half))
            # Step advection with subtle vortex curl & gravity
            cur[idx] = [px + vx * dt, max(0.08, py + vy * dt), pz + vz * dt]
            vel[idx] = [vx * 0.985 - vz * 0.04, vy * 0.98 - 0.12 * dt, vz * 0.985 + vx * 0.04]

        xs = [p[0] for p in frame_pts]
        ys = [p[1] for p in frame_pts]
        zs = [p[2] for p in frame_pts]
        tc = Usd.TimeCode(float(f))
        pts_attr.Set(Vt.Vec3fArray(frame_pts), tc)
        ext_attr.Set(Vt.Vec3fArray([Gf.Vec3f(min(xs), min(ys), min(zs)), Gf.Vec3f(max(xs), max(ys), max(zs))]), tc)
        frame_captions.append(f"VEX Sim ({preset}) · {len(cur)} bodies · frame {f}/{frames}")

    _add_studio_rig(stage, frames=frames, ext_m=[3.8, 3.2, 3.8], orbit_turns=0.5)
    mid = max(2, frames // 2)
    chapters = [
        {"label": f"VEX Emit ({preset})", "start_frame": 1, "end_frame": mid},
        {"label": "Advection & Dispersion", "start_frame": mid + 1, "end_frame": frames},
    ]
    stage.GetRootLayer().Save()
    return frame_captions, chapters


def _build_timelapse_stage(
    stage_path: Path,
    *,
    frames: int,
    stages: list[tuple[str, Path]] | None,
) -> tuple[list[str], list[dict[str, Any]]]:
    """Author a multi-step Houdini 22 build timelapse USD stage with labeled chapter holds."""
    import hou
    from pxr import Usd, UsdGeom, UsdShade, Vt

    stage = Usd.Stage.CreateNew(str(stage_path))
    UsdGeom.SetStageUpAxis(stage, UsdGeom.Tokens.y)
    UsdGeom.SetStageMetersPerUnit(stage, 1.0)
    world = UsdGeom.Xform.Define(stage, "/World")
    stage.SetDefaultPrim(world.GetPrim())

    step_defs: list[tuple[str, Any]] = []  # (label, usd_prim)
    max_ext = [2.2, 3.2, 2.2]

    if stages:
        for i, (label, sp) in enumerate(stages, start=1):
            xf = UsdGeom.Xform.Define(stage, f"/World/Step_{i:02d}")
            xf.GetPrim().GetReferences().AddReference(str(Path(sp).resolve()))
            e = _compute_extents_m(Path(sp))
            max_ext = [max(max_ext[0], e[0]), max(max_ext[1], e[1]), max(max_ext[2], e[2])]
            step_defs.append((label, xf))
    else:
        # 4 real progressive Houdini 22 network stages: Base -> Tiers -> Kitbash Packer -> Look-Dev Material
        hou.hipFile.clear(suppress_save_prompt=True)

        geo = hou.node("/obj").createNode("geo", "tl_monolith", run_init_scripts=False)
        sub, parms_spec = build_parametric_monolith_subnet(geo, "stepped_monolith")
        ptg = sub.parmTemplateGroup()
        for pname, pmeta in parms_spec.items():
            if ptg.find(pname) is None:
                ptg.append(
                    hou.FloatParmTemplate(
                        pname,
                        str(pmeta["label"]),
                        1,
                        default_value=(float(pmeta["default"]),),
                        min=float(pmeta["min"]),
                        max=float(pmeta["max"]),
                    )
                )
        sub.setParmTemplateGroup(ptg)

        # Step 1: Base Plinth Massing
        sub.parm("base_width").set(2.0)
        sub.parm("total_height").set(2.4)
        g1 = sub.node("plinth_base").geometry()
        arr1 = _sop_geo_to_arrays(g1)

        # Step 2: Stepped Architectural Tiers
        sub.parm("base_width").set(2.2)
        sub.parm("total_height").set(3.4)
        arr2 = _sop_geo_to_arrays(sub.node("OUT").geometry())

        # Step 3: Procedural Masonry Kitbash Packer (copytopoints::2.0)
        pk_res = build_procedural_packer(rows=4, cols=6, seed=7, keep_network=True)
        pk_geo_node = hou.node(pk_res["node_path"])
        arr3 = _sop_geo_to_arrays(pk_geo_node.node("OUT_PACKED").geometry())
        pk_geo_node.destroy()

        # Step 4: Full Architectural Hero Monolith Look-Dev
        sub.parm("base_width").set(2.4)
        sub.parm("total_height").set(4.2)
        arr4 = _sop_geo_to_arrays(sub.node("OUT").geometry())
        geo.destroy()

        configs = [
            ("Step 1/4: Base Plinth Massing (Box SOP)", arr1, (0.45, 0.47, 0.50), 0.78),
            ("Step 2/4: Stepped Architectural Tiers (HDA)", arr2, (0.54, 0.53, 0.51), 0.62),
            ("Step 3/4: Kitbash Surface Packer (copytopoints::2.0)", arr3, (0.60, 0.54, 0.46), 0.52),
            ("Step 4/4: Final MaterialX Look-Dev Assembly", arr4, (0.66, 0.60, 0.52), 0.38),
        ]

        for idx, (label, (pts, fvc, fvi, ext), rgb, rough) in enumerate(configs, start=1):
            m = UsdGeom.Mesh.Define(stage, f"/World/Step_{idx:02d}")
            m.CreatePointsAttr(Vt.Vec3fArray(pts))
            m.CreateFaceVertexCountsAttr(Vt.IntArray(fvc))
            m.CreateFaceVertexIndicesAttr(Vt.IntArray(fvi))
            m.CreateExtentAttr(Vt.Vec3fArray(ext))
            m.CreateSubdivisionSchemeAttr(UsdGeom.Tokens.none)
            m.CreateOrientationAttr(UsdGeom.Tokens.rightHanded)
            mat = author_pbr_material(
                stage,
                f"/World/Materials/step_mat_{idx:02d}",
                PbrMaterialSpec(name=f"step_mat_{idx:02d}", fallback_rgb=rgb, roughness_default=rough, metalness_default=0.0),
            )
            UsdShade.MaterialBindingAPI.Apply(m.GetPrim()).Bind(mat)
            dx = float(ext[1][0] - ext[0][0])
            dy = float(ext[1][1] - ext[0][1])
            dz = float(ext[1][2] - ext[0][2])
            max_ext = [max(max_ext[0], dx), max(max_ext[1], dy), max(max_ext[2], dz)]
            step_defs.append((label, m))

    n_steps = max(1, len(step_defs))
    frames = max(frames, n_steps)
    per_step = max(1, frames // n_steps)

    # Toggle visibility cleanly across frames
    vis_attrs = [UsdGeom.Imageable(prim).CreateVisibilityAttr() for _, prim in step_defs]
    frame_captions: list[str] = []
    chapters: list[dict[str, Any]] = []

    for si, (label, _) in enumerate(step_defs):
        start_f = si * per_step + 1
        end_f = frames if si == n_steps - 1 else (si + 1) * per_step
        chapters.append({"label": label, "start_frame": start_f, "end_frame": end_f})

    for f in range(1, frames + 1):
        active_si = min(n_steps - 1, (f - 1) // per_step)
        tc = Usd.TimeCode(float(f))
        for si, va in enumerate(vis_attrs):
            va.Set(UsdGeom.Tokens.inherited if si == active_si else UsdGeom.Tokens.invisible, tc)
        frame_captions.append(step_defs[active_si][0])

    _add_studio_rig(stage, frames=frames, ext_m=max_ext, orbit_turns=0.75)
    stage.GetRootLayer().Save()
    return frame_captions, chapters


def _burn_hud_overlay(
    src_png: Path,
    dst_png: Path,
    *,
    title: str,
    mode: str,
    caption: str,
    frame_idx: int,
    total_frames: int,
    renderer: str,
) -> None:
    from PIL import Image, ImageDraw

    img = Image.open(src_png).convert("RGBA")
    w, h = img.size
    overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)

    top_h = max(24, int(h * 0.085))
    bot_h = max(28, int(h * 0.105))

    # Translucent Titanium Dark HUD bars
    draw.rectangle([(0, 0), (w, top_h)], fill=(14, 17, 22, 198))
    draw.rectangle([(0, h - bot_h), (w, h)], fill=(14, 17, 22, 206))

    # Top title + frame counter
    pad = max(8, int(w * 0.025))
    top_left = f"H22 HARNESS [{mode.upper()}]  {title}"
    top_right = f"F{frame_idx:03d}/{total_frames:03d}  {renderer.replace('BRAY_Hd', '')}"
    draw.text((pad, max(4, (top_h - 12) // 2)), top_left[:54], fill=(235, 240, 248, 255))
    tw = max(72, len(top_right) * 6 + 6)
    draw.text((max(pad, w - tw - pad), max(4, (top_h - 12) // 2)), top_right, fill=(116, 192, 252, 255))

    # Bottom caption + progress bar
    draw.text((pad, h - bot_h + 5), caption[:64], fill=(226, 232, 240, 255))
    bar_y = h - 5
    draw.rectangle([(0, bar_y), (w, h)], fill=(38, 45, 58, 220))
    prog_w = int(w * (frame_idx / max(1, total_frames)))
    draw.rectangle([(0, bar_y), (prog_w, h)], fill=(56, 189, 248, 255))

    out = Image.alpha_composite(img, overlay).convert("RGB")
    out.save(dst_png)


def render_video_harness(
    *,
    out_mp4: str | Path,
    mode: str = "sweep",
    usd_path: str | Path | None = None,
    frames: int = 24,
    fps: int = 12,
    res: int = 512,
    spp: int = 8,
    title: str = "Houdini 22 Studio Harness",
    sweep_range: tuple[float, float] = (1.4, 4.4),
    velocity_preset: str = "swirl",
    stages: list[tuple[str, str | Path]] | None = None,
) -> dict[str, Any]:
    """Render a real Karma XPU -> Pillow HUD -> H.264 MP4 visual verification harness video."""
    t0 = time.perf_counter()
    mode_key = str(mode or "sweep").strip().lower()
    if mode_key not in ("sweep", "sim", "timelapse"):
        return {"ok": False, "error": f"Unknown mode {mode!r}; expected sweep|sim|timelapse"}

    out_p = Path(out_mp4).resolve()
    out_p.parent.mkdir(parents=True, exist_ok=True)
    # Ensure even pixel dimensions for H.264 yuv420p
    res_even = max(128, int(res) - (int(res) % 2))
    n_frames = max(2, min(120, int(frames)))
    fps_val = max(2, min(30, int(fps)))

    with tempfile.TemporaryDirectory(prefix=f"h22_harness_{mode_key}_") as td:
        tdir = Path(td)
        stage_p = tdir / "harness_stage.usda"

        if mode_key == "sweep":
            u_p = Path(usd_path).resolve() if usd_path else None
            captions, chapters = _build_sweep_stage(
                stage_p,
                frames=n_frames,
                usd_path=u_p,
                sweep_range=sweep_range,
            )
        elif mode_key == "sim":
            captions, chapters = _build_sim_stage(
                stage_p,
                frames=n_frames,
                velocity_preset=velocity_preset,
            )
        else:
            st_norm = [(lbl, Path(p)) for lbl, p in stages] if stages else None
            captions, chapters = _build_timelapse_stage(
                stage_p,
                frames=n_frames,
                stages=st_norm,
            )

        n_frames = len(captions)
        raw_pattern = str(tdir / "raw_$F4.png")

        renderer_used = ""
        render_ok = False
        last_err = ""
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
                str(stage_p),
            ]
            proc = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=240)
            first_frame = tdir / "raw_0001.png"
            last_frame = tdir / f"raw_{n_frames:04d}.png"
            if proc.returncode == 0 and first_frame.is_file() and last_frame.is_file():
                render_ok = True
                renderer_used = renderer
                break
            last_err = (proc.stderr or proc.stdout or "")[-600:]

        if not render_ok:
            return {"ok": False, "error": f"Karma husk render failed: {last_err}"}

        # Burn crisp Studio HUD overlay onto each rendered frame
        for f in range(1, n_frames + 1):
            src_f = tdir / f"raw_{f:04d}.png"
            dst_f = tdir / f"hud_{f:04d}.png"
            _burn_hud_overlay(
                src_f,
                dst_f,
                title=title,
                mode=mode_key,
                caption=captions[f - 1] if f - 1 < len(captions) else title,
                frame_idx=f,
                total_frames=n_frames,
                renderer=renderer_used,
            )

        # Encode H.264 MP4 (+faststart for instant browser streaming)
        ff_cmd = [
            FFMPEG_BIN,
            "-y",
            "-framerate",
            str(fps_val),
            "-i",
            str(tdir / "hud_%04d.png"),
            "-c:v",
            "libx264",
            "-preset",
            "fast",
            "-crf",
            "20",
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "+faststart",
            str(out_p),
        ]
        ff = subprocess.run(ff_cmd, capture_output=True, text=True, check=False, timeout=120)
        if ff.returncode != 0 or not out_p.is_file() or out_p.stat().st_size < 1000:
            return {"ok": False, "error": f"ffmpeg encode failed: {(ff.stderr or ff.stdout)[-500:]}"}

    elapsed_s = round(time.perf_counter() - t0, 2)
    manifest_p = out_p.with_suffix(".manifest.json")
    manifest = {
        "ok": True,
        "mode": mode_key,
        "title": title,
        "mp4_path": str(out_p),
        "manifest_path": str(manifest_p),
        "frames": n_frames,
        "fps": fps_val,
        "duration_s": round(n_frames / float(fps_val), 2),
        "res": res_even,
        "spp": int(spp),
        "renderer": renderer_used,
        "size_bytes": out_p.stat().st_size,
        "chapters": chapters,
        "elapsed_s": elapsed_s,
    }
    manifest_p.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return manifest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Houdini 22 Visual Video Harness (Karma XPU -> MP4)")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_r = sub.add_parser("render", help="Render an H.264 MP4 visual verification harness")
    p_r.add_argument("--out", required=True, help="Output .mp4 file path")
    p_r.add_argument("--mode", choices=["sweep", "sim", "timelapse"], default="sweep")
    p_r.add_argument("--usd", default=None, help="Optional USD asset path for sweep turntable")
    p_r.add_argument("--frames", type=int, default=24)
    p_r.add_argument("--fps", type=int, default=12)
    p_r.add_argument("--res", type=int, default=512)
    p_r.add_argument("--spp", type=int, default=8)
    p_r.add_argument("--title", default="Houdini 22 Studio Harness")
    p_r.add_argument("--preset", default="swirl", help="Velocity preset for sim mode")

    args = parser.parse_args(argv)
    if args.cmd == "render":
        res = render_video_harness(
            out_mp4=args.out,
            mode=args.mode,
            usd_path=args.usd,
            frames=args.frames,
            fps=args.fps,
            res=args.res,
            spp=args.spp,
            title=args.title,
            velocity_preset=args.preset,
        )
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
