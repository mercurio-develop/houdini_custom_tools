"""Headless pre-rig mesh normalization, canonical KineFX guide skeleton builder,
and pluggable skeleton predictor bridge (native_guide / SkinTokens / UniRig) for Houdini 22.0.429.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import pathlib
import subprocess
import sys
from typing import Any

from tools.mw_studio.comfy_client import gpu_exclusive_for_comfy

DEFAULT_HYTHON = pathlib.Path("/opt/hfs22.0.429/bin/hython")
SKINTOKENS_ROOT = pathlib.Path(
    os.environ.get("MW_SKINTOKENS_ROOT", "/home/tushita/lab/research/houdini-td-repos/SkinTokens")
)
UNIRIG_ROOT = pathlib.Path(
    os.environ.get("MW_UNIRIG_ROOT", "/home/tushita/lab/research/houdini-td-repos/UniRig")
)

# Lab-calibrated Stage 11 Biharmonic / VDB prep brackets (BRACKET_AND_CONTRACTS.md).
PREP_PROFILES: dict[str, dict[str, float]] = {
    "default_mid": {
        "vdb_voxel": 0.032,
        "tet_scale": 0.050,
        "max_tet": 0.100,
        "close_offset": 0.015,
    },
    "hero_high": {
        "vdb_voxel": 0.020,
        "tet_scale": 0.028,
        "max_tet": 0.055,
        "close_offset": 0.012,
    },
}

# Normalized canonical biped skeleton inside unit bbox X in [-0.5, 0.5], Y in [0, 1], Z in [-0.5, 0.5].
_CENTER_BIPED: tuple[tuple[str, str | None, tuple[float, float, float]], ...] = (
    ("C_pelvis", None, (0.0, 0.52, 0.0)),
    ("C_spine01", "C_pelvis", (0.0, 0.60, 0.0)),
    ("C_spine02", "C_spine01", (0.0, 0.69, 0.0)),
    ("C_chest", "C_spine02", (0.0, 0.77, 0.0)),
    ("C_neck", "C_chest", (0.0, 0.85, 0.0)),
    ("C_head", "C_neck", (0.0, 0.93, 0.02)),
)

# Left-side canonical chains mirrored cleanly to R_* with exact sign flip on X.
_LEFT_BIPED: tuple[tuple[str, str, tuple[float, float, float]], ...] = (
    ("clavicle", "C_chest", (0.09, 0.81, 0.0)),
    ("upperarm", "L_clavicle", (0.20, 0.80, 0.0)),
    ("forearm", "L_upperarm", (0.31, 0.67, -0.02)),
    ("hand", "L_forearm", (0.40, 0.55, 0.01)),
    ("thigh", "C_pelvis", (0.11, 0.49, 0.0)),
    ("shin", "L_thigh", (0.11, 0.28, 0.02)),
    ("foot", "L_shin", (0.11, 0.06, -0.02)),
    ("toe", "L_foot", (0.11, 0.02, 0.14)),
)


def default_biped_guide_joints() -> list[dict[str, Any]]:
    """Return canonical context-tagged biped guide joints in normalized bbox space."""
    joints: list[dict[str, Any]] = []
    for name, parent, pos in _CENTER_BIPED:
        joints.append({"name": name, "parent": parent, "side": "C", "pos": list(pos)})
    for suffix, parent, (nx, ny, nz) in _LEFT_BIPED:
        joints.append({"name": f"L_{suffix}", "parent": parent, "side": "L", "pos": [nx, ny, nz]})
        r_parent = parent.replace("L_", "R_", 1) if parent.startswith("L_") else parent
        joints.append({"name": f"R_{suffix}", "parent": r_parent, "side": "R", "pos": [-nx, ny, nz]})
    return joints


def fit_guide_joints_to_bbox(
    joints: list[dict[str, Any]],
    bbox: tuple[tuple[float, float, float], tuple[float, float, float]],
) -> list[dict[str, Any]]:
    """Fit normalized guide joints proportionally inside `bbox = (bmin, bmax)` preserving exact L-R symmetry."""
    bmin, bmax = bbox
    cx = 0.5 * (bmin[0] + bmax[0])
    cz = 0.5 * (bmin[2] + bmax[2])
    sx = max(float(bmax[0] - bmin[0]), 1e-4)
    sy = max(float(bmax[1] - bmin[1]), 1e-4)
    sz = max(float(bmax[2] - bmin[2]), 1e-4)

    fitted: list[dict[str, Any]] = []
    for j in joints:
        nx, ny, nz = j["pos"]
        pos = [
            round(cx + nx * sx, 6),
            round(bmin[1] + ny * sy, 6),
            round(cz + nz * sz, 6),
        ]
        fitted.append({**j, "pos": pos})
    return fitted


def measure_mirror_symmetry(
    joints: list[dict[str, Any]],
    center_x: float | None = None,
) -> float:
    """Max Euclidean L-R mirror error in metres across paired L_*/R_* joints."""
    by_name = {j["name"]: j["pos"] for j in joints}
    if center_x is None:
        pelvis = by_name.get("C_pelvis")
        center_x = float(pelvis[0]) if pelvis else 0.0
    max_err = 0.0
    for name, lpos in by_name.items():
        if not name.startswith("L_"):
            continue
        rpos = by_name.get("R_" + name[2:])
        if rpos is None:
            continue
        expected_r = (2.0 * center_x - lpos[0], lpos[1], lpos[2])
        err = math.dist(expected_r, rpos)
        max_err = max(max_err, err)
    return max_err


def measure_containment(
    joints: list[dict[str, Any]],
    bbox: tuple[tuple[float, float, float], tuple[float, float, float]],
    margin: float = 1e-3,
) -> float:
    """Fraction of joints lying inside `bbox` (with small numerical margin)."""
    if not joints:
        return 0.0
    bmin, bmax = bbox
    inside = 0
    for j in joints:
        x, y, z = j["pos"]
        if (
            bmin[0] - margin <= x <= bmax[0] + margin
            and bmin[1] - margin <= y <= bmax[1] + margin
            and bmin[2] - margin <= z <= bmax[2] + margin
        ):
            inside += 1
    return inside / len(joints)


def backend_status() -> dict[str, Any]:
    """Inspect local availability of skeleton backends without downloading anything."""
    hython_path = DEFAULT_HYTHON if DEFAULT_HYTHON.is_file() else pathlib.Path("/opt/hfs22.0/bin/hython")
    unirig_script = UNIRIG_ROOT / "launch" / "inference" / "generate_skeleton.sh"
    skintokens_ok = SKINTOKENS_ROOT.is_dir() and any(
        (SKINTOKENS_ROOT / cand).exists() for cand in ("README.md", "pyproject.toml", "inference.py", "run.py")
    )
    return {
        "default": "native_guide",
        "hython": {"path": str(hython_path), "available": hython_path.is_file()},
        "backends": {
            "native_guide": {
                "available": True,
                "vram_gb": 0.0,
                "formats": [".bgeo.sc", ".obj", ".fbx", ".glb", ".usd"],
                "note": "Houdini 22 KineFX canonical guide + rigdoctor + skeletonmirror",
            },
            "skintokens": {
                "available": skintokens_ok,
                "root": str(SKINTOKENS_ROOT),
                "vram_gb": 14.0,
                "formats": [".obj", ".fbx", ".glb"],
                "guarded_by": "tools.mw_studio.comfy_client.gpu_exclusive_for_comfy",
            },
            "unirig": {
                "available": unirig_script.is_file(),
                "root": str(UNIRIG_ROOT),
                "entrypoint": str(unirig_script),
                "vram_gb": 12.0,
                "formats": [".obj", ".fbx", ".glb"],
                "guarded_by": "tools.mw_studio.comfy_client.gpu_exclusive_for_comfy",
            },
        },
    }


def _build_hython_scene(
    mesh_path: pathlib.Path | None,
    out_dir: pathlib.Path,
    profile_name: str,
) -> dict[str, Any]:
    """Run Houdini 22.0.429 pre-rig VDB/island prep, canonical skeleton, rigdoctor, and skeletonmirror."""
    import hou  # type: ignore[import-not-found]

    if profile_name not in PREP_PROFILES:
        raise ValueError(f"unknown profile {profile_name!r}; expected one of {sorted(PREP_PROFILES)}")
    prof = PREP_PROFILES[profile_name]

    hou.hipFile.clear(suppress_save_prompt=True)
    obj = hou.node("/obj")
    geo = obj.createNode("geo", "apex_prerig")

    if mesh_path is not None and mesh_path.is_file():
        src_node = geo.createNode("file", "input_mesh")
        src_node.parm("file").set(str(mesh_path))
    else:
        # Watertight procedural humanoid proxy (merged overlapping boxes) for headless proof
        merge_parts = geo.createNode("merge", "proxy_parts")
        parts = [
            ("torso", (0.42, 0.56, 0.24), (0.0, 1.18, 0.0)),
            ("pelvis", (0.38, 0.22, 0.24), (0.0, 0.86, 0.0)),
            ("head", (0.22, 0.24, 0.22), (0.0, 1.60, 0.0)),
            ("l_arm", (0.36, 0.14, 0.14), (0.36, 1.32, 0.0)),
            ("r_arm", (0.36, 0.14, 0.14), (-0.36, 1.32, 0.0)),
            ("l_leg", (0.16, 0.82, 0.16), (0.11, 0.41, 0.0)),
            ("r_leg", (0.16, 0.82, 0.16), (-0.11, 0.41, 0.0)),
        ]
        for pname, size, center in parts:
            box = geo.createNode("box", pname)
            box.parmTuple("size").set(size)
            box.parmTuple("t").set(center)
            merge_parts.setNextInput(box)
        src_node = merge_parts

    # Pre-rig watertight VDB remesh + morphological close island guard + connectivity check
    vdb_from = geo.createNode("vdbfrompolygons", "vdb_prep")
    vdb_from.setInput(0, src_node)
    vdb_from.parm("voxelsize").set(prof["vdb_voxel"])

    vdb_close = geo.createNode("vdbreshapesdf", "island_close")
    vdb_close.setInput(0, vdb_from)
    if vdb_close.parm("operation") is not None:
        vdb_close.parm("operation").set("close")
    if vdb_close.parm("offset") is not None:
        vdb_close.parm("offset").set(prof["close_offset"])

    conv = geo.createNode("convertvdb", "to_poly")
    conv.setInput(0, vdb_close)
    conv.parm("conversion").set("poly")

    conn = geo.createNode("connectivity", "island_guard")
    conn.setInput(0, conv)
    conn.parm("connecttype").set(0)  # primitives
    conn.cook(force=True)

    prep_geo = conn.geometry()
    bb = prep_geo.boundingBox()
    bmin = tuple(bb.minvec())
    bmax = tuple(bb.maxvec())
    class_attr = prep_geo.findPrimAttrib("class")
    island_ids = {p.intAttribValue(class_attr) for p in prep_geo.prims()} if class_attr else {0}

    fitted = fit_guide_joints_to_bbox(default_biped_guide_joints(), (bmin, bmax))

    # Build KineFX guide skeleton geometry via a Python SOP
    skel_py = geo.createNode("python", "guide_skeleton")
    skel_code = f"""
import json, hou
geo = hou.pwd().geometry()
geo.clear()
name_attr = geo.addAttrib(hou.attribType.Point, "name", "")
joints = json.loads({json.dumps(json.dumps(fitted))})
pts = {{}}
for j in joints:
    pt = geo.createPoint()
    pt.setPosition(hou.Vector3(*j["pos"]))
    pt.setAttribValue(name_attr, j["name"])
    pts[j["name"]] = pt
for j in joints:
    p = j.get("parent")
    if p and p in pts:
        poly = geo.createPolygon(is_closed=False)
        poly.addVertex(pts[p])
        poly.addVertex(pts[j["name"]])
"""
    skel_py.parm("python").set(skel_code)

    rigdoc = geo.createNode("kinefx::rigdoctor", "rig_doctor")
    rigdoc.setInput(0, skel_py)
    if rigdoc.parm("inittransforms") is not None:
        rigdoc.parm("inittransforms").set(1)
    rigdoc.cook(force=True)

    # Optional kinefx::skeletonmirror node verification when present in H22
    mirror_node = None
    try:
        mirror_node = geo.createNode("kinefx::skeletonmirror", "mirror_check")
        mirror_node.setInput(0, rigdoc)
        mirror_node.cook(force=True)
    except (hou.Error, RuntimeError, AttributeError):
        mirror_node = None

    final_node = rigdoc
    final_geo = final_node.geometry()
    has_xform = final_geo.findPointAttrib("transform") is not None
    has_local = final_geo.findPointAttrib("localtransform") is not None

    cook_errors = sum(
        len(n.errors())
        for n in (vdb_from, vdb_close, conv, conn, skel_py, rigdoc)
        if n is not None
    )

    out_dir.mkdir(parents=True, exist_ok=True)
    skel_bgeo = out_dir / "guide_skeleton.bgeo.sc"
    prep_bgeo = out_dir / "prep_mesh.bgeo.sc"
    final_geo.saveToFile(str(skel_bgeo))
    prep_geo.saveToFile(str(prep_bgeo))

    # Re-measure symmetry directly from cooked Houdini points
    cooked_joints = [
        {"name": pt.stringAttribValue("name"), "pos": list(pt.position())}
        for pt in final_geo.points()
    ]
    sym_err = measure_mirror_symmetry(cooked_joints)
    contain = measure_containment(cooked_joints, (bmin, bmax))

    return {
        "ok": cook_errors == 0 and has_xform and has_local and sym_err <= 1e-4 and contain >= 0.90,
        "houdini_version": hou.applicationVersionString(),
        "profile": profile_name,
        "vdb_voxel": prof["vdb_voxel"],
        "prep_prims": len(prep_geo.prims()),
        "island_count": len(island_ids),
        "joint_count": len(cooked_joints),
        "rigdoctor_has_transform": has_xform,
        "rigdoctor_has_localtransform": has_local,
        "skeletonmirror_cooked": mirror_node is not None and not mirror_node.errors(),
        "bone_symmetry_err_m": round(sym_err, 6),
        "containment_ratio": round(contain, 4),
        "cook_errors": cook_errors,
        "skeleton_bgeo": str(skel_bgeo),
        "prep_bgeo": str(prep_bgeo),
        "bbox": [list(bmin), list(bmax)],
    }


def _run_external_backend(
    backend: str,
    mesh_path: pathlib.Path,
    out_dir: pathlib.Path,
) -> dict[str, Any]:
    """Invoke SkinTokens or UniRig under the single-GPU lock; raises cleanly if unavailable."""
    st = backend_status()["backends"].get(backend, {})
    if not st.get("available"):
        raise RuntimeError(f"backend {backend!r} is not installed locally")
    if not mesh_path.is_file():
        raise FileNotFoundError(f"input mesh not found: {mesh_path}")

    out_dir.mkdir(parents=True, exist_ok=True)
    with gpu_exclusive_for_comfy(auto_yield=True):
        if backend == "unirig":
            script = UNIRIG_ROOT / "launch" / "inference" / "generate_skeleton.sh"
            out_fbx = out_dir / f"{mesh_path.stem}_unirig.fbx"
            cmd = ["bash", str(script), "--input", str(mesh_path), "--output", str(out_fbx)]
            res = subprocess.run(cmd, cwd=str(UNIRIG_ROOT), capture_output=True, text=True, check=False)
            return {
                "ok": res.returncode == 0 and out_fbx.is_file(),
                "backend": "unirig",
                "output_path": str(out_fbx),
                "returncode": res.returncode,
                "stderr_tail": (res.stderr or "")[-400:],
            }
        # SkinTokens adapter
        out_fbx = out_dir / f"{mesh_path.stem}_skintokens.fbx"
        entry = next(
            (SKINTOKENS_ROOT / c for c in ("inference.py", "run.py") if (SKINTOKENS_ROOT / c).is_file()),
            None,
        )
        if entry is None:
            raise RuntimeError(f"SkinTokens entrypoint not found under {SKINTOKENS_ROOT}")
        cmd = [sys.executable, str(entry), "--input", str(mesh_path), "--output", str(out_fbx)]
        res = subprocess.run(cmd, cwd=str(SKINTOKENS_ROOT), capture_output=True, text=True, check=False)
        return {
            "ok": res.returncode == 0 and out_fbx.is_file(),
            "backend": "skintokens",
            "output_path": str(out_fbx),
            "returncode": res.returncode,
            "stderr_tail": (res.stderr or "")[-400:],
        }


def run_skeleton_bridge(
    *,
    mesh_path: str | pathlib.Path | None,
    out_dir: str | pathlib.Path,
    profile: str = "default_mid",
    backend: str = "native_guide",
    use_hython: bool = True,
    fallback_to_native: bool = True,
) -> dict[str, Any]:
    """Run pre-rig prep and guide skeleton generation through the selected backend."""
    out = pathlib.Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    mpath = pathlib.Path(mesh_path) if mesh_path else None

    selected = backend
    fallback_reason: str | None = None
    external_meta: dict[str, Any] | None = None

    if backend in ("skintokens", "unirig"):
        if mpath is None or not backend_status()["backends"][backend]["available"]:
            if not fallback_to_native:
                raise RuntimeError(f"backend {backend!r} unavailable or mesh_path missing")
            fallback_reason = f"{backend} unavailable locally; fell back to native_guide"
            selected = "native_guide"
        else:
            external_meta = _run_external_backend(backend, mpath, out)
            if not external_meta.get("ok") and fallback_to_native:
                fallback_reason = f"{backend} failed (rc={external_meta.get('returncode')}); fell back to native_guide"
                selected = "native_guide"

    if selected == "native_guide":
        if use_hython:
            result = _build_hython_scene(mpath, out, profile)
        else:
            bbox = ((-0.45, 0.0, -0.22), (0.45, 1.80, 0.22))
            fitted = fit_guide_joints_to_bbox(default_biped_guide_joints(), bbox)
            result = {
                "ok": True,
                "profile": profile,
                "vdb_voxel": PREP_PROFILES[profile]["vdb_voxel"],
                "joint_count": len(fitted),
                "bone_symmetry_err_m": round(measure_mirror_symmetry(fitted), 6),
                "containment_ratio": round(measure_containment(fitted, bbox), 4),
                "cook_errors": 0,
            }
    else:
        result = dict(external_meta or {"ok": False})

    result["backend"] = selected
    result["requested_backend"] = backend
    if fallback_reason:
        result["fallback_reason"] = fallback_reason

    report_path = out / "guide_report.json"
    result["report_json"] = str(report_path)
    report_path.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    return result


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Houdini 22 APEX pre-rig & skeleton bridge.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    st = sub.add_parser("status", help="Report local availability of skeleton backends")
    st.add_argument("--json", action="store_true", dest="as_json")

    rn = sub.add_parser("run", help="Run pre-rig prep and skeleton generation")
    rn.add_argument("--mesh", default=None)
    rn.add_argument("--out", required=True)
    rn.add_argument("--profile", default="default_mid", choices=sorted(PREP_PROFILES))
    rn.add_argument("--backend", default="native_guide", choices=("native_guide", "skintokens", "unirig"))
    rn.add_argument("--no-hython", action="store_true")

    args = ap.parse_args(argv)
    if args.cmd == "status":
        data = backend_status()
        print(json.dumps(data, indent=2) if args.as_json else f"default={data['default']} backends={list(data['backends'])}")
        return 0

    res = run_skeleton_bridge(
        mesh_path=args.mesh,
        out_dir=args.out,
        profile=args.profile,
        backend=args.backend,
        use_hython=not args.no_hython,
    )
    print(json.dumps(res, indent=2))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
