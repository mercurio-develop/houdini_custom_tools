"""Headless Houdini 22.0.429 Composable APEX Auto-Rigging Engine.

Implements Stage 11 Crucible-verified invariants:
1. Lab-calibrated Biharmonic skinning profiles (`default_mid`, `hero_high`) through
   `kinefx::rigdoctor(inittransforms=1)` -> 3-input `kinefx::jointcapturebiharmonic`
   (0=RestGeo, 1=CapturePose, 2=AnimPose) with quantitative 4-bone sparsity check.
2. Packed APEX character assembly via `apex::packcharacter` ports 1, 2, 3 plus
   toggleable modular components (`fk_base`, `biped_ikfk`, `ribbon_spine`,
   `reverse_foot` via `apex::autorigcomponent::3.0`, `head_eye_lookat` via
   `apex::rigscriptcomponent::2.0`), programmatic `apex.Graph()` template verification,
   and `apex::mapcharacter` canonical biped limb mapping.
3. Strict OpenUSD `UsdSkel` export via LOP `kinefx::sopcharacterimport` ->
   `configurelayer(setdefaultprim=1, defaultprim="/Character")` ->
   `usd_rop(savestyle="flattenalllayers")` verified with `usdchecker --strict`.
"""
from __future__ import annotations

import argparse
import json
import pathlib
import subprocess
import sys
from typing import Any

USDCHECKER_BIN = pathlib.Path("/opt/hfs22.0/bin/usdchecker")

BIHARMONIC_PROFILES: dict[str, dict[str, float]] = {
    "default_mid": {
        "vdb_voxel": 0.032,
        "tet_scale": 0.050,
        "max_tet": 0.100,
    },
    "hero_high": {
        "vdb_voxel": 0.020,
        "tet_scale": 0.028,
        "max_tet": 0.055,
    },
}

ALL_COMPONENTS: tuple[str, ...] = (
    "fk_base",
    "biped_ikfk",
    "ribbon_spine",
    "reverse_foot",
    "head_eye_lookat",
)

# Canonical 22-joint biped hierarchy (parent_name, pos_xyz)
CANONICAL_BIPED_JOINTS: tuple[tuple[str, str | None, tuple[float, float, float]], ...] = (
    ("Hips", None, (0.0, 0.96, 0.0)),
    ("Spine", "Hips", (0.0, 1.12, 0.0)),
    ("Spine1", "Spine", (0.0, 1.28, 0.0)),
    ("Spine2", "Spine1", (0.0, 1.44, 0.0)),
    ("Neck", "Spine2", (0.0, 1.56, 0.0)),
    ("Head", "Neck", (0.0, 1.70, 0.0)),
    ("LeftShoulder", "Spine2", (0.10, 1.48, 0.0)),
    ("LeftArm", "LeftShoulder", (0.20, 1.46, 0.0)),
    ("LeftForeArm", "LeftArm", (0.44, 1.46, 0.0)),
    ("LeftHand", "LeftForeArm", (0.68, 1.46, 0.0)),
    ("RightShoulder", "Spine2", (-0.10, 1.48, 0.0)),
    ("RightArm", "RightShoulder", (-0.20, 1.46, 0.0)),
    ("RightForeArm", "RightArm", (-0.44, 1.46, 0.0)),
    ("RightHand", "RightForeArm", (-0.68, 1.46, 0.0)),
    ("LeftUpLeg", "Hips", (0.11, 0.92, 0.0)),
    ("LeftLeg", "LeftUpLeg", (0.11, 0.50, 0.0)),
    ("LeftFoot", "LeftLeg", (0.11, 0.09, 0.0)),
    ("LeftToeBase", "LeftFoot", (0.11, 0.03, 0.14)),
    ("RightUpLeg", "Hips", (-0.11, 0.92, 0.0)),
    ("RightLeg", "RightUpLeg", (-0.11, 0.50, 0.0)),
    ("RightFoot", "RightLeg", (-0.11, 0.09, 0.0)),
    ("RightToeBase", "RightFoot", (-0.11, 0.03, 0.14)),
)


def _set_parm_if_exists(node: Any, name: str, value: Any) -> bool:
    parm = node.parm(name)
    if parm is None:
        return False
    parm.set(value)
    return True


def _build_watertight_humanoid_sop(geo_node: Any, vdb_voxel: float) -> Any:
    """Create a watertight T-pose humanoid mesh matching the Stage 11 Lab bracket geometry."""
    parts: list[Any] = []

    def add_box(name: str, size: tuple[float, float, float], center: tuple[float, float, float]) -> None:
        b = geo_node.createNode("box", name)
        b.parmTuple("size").set(size)
        b.parmTuple("t").set(center)
        parts.append(b)

    def add_sphere(name: str, rad: tuple[float, float, float], center: tuple[float, float, float]) -> None:
        s = geo_node.createNode("sphere", name)
        s.parm("type").set("poly")
        s.parmTuple("rad").set(rad)
        s.parmTuple("t").set(center)
        parts.append(s)

    # Torso, pelvis, neck, head
    add_box("pelvis", (0.32, 0.22, 0.20), (0.0, 0.95, 0.0))
    add_box("torso", (0.36, 0.50, 0.22), (0.0, 1.30, 0.0))
    add_box("neck", (0.11, 0.14, 0.11), (0.0, 1.58, 0.0))
    add_sphere("head", (0.11, 0.13, 0.12), (0.0, 1.72, 0.0))
    # Arms (T-pose)
    add_box("l_arm", (0.58, 0.11, 0.11), (0.44, 1.46, 0.0))
    add_box("r_arm", (0.58, 0.11, 0.11), (-0.44, 1.46, 0.0))
    # Legs & feet
    add_box("l_leg", (0.14, 0.88, 0.15), (0.11, 0.48, 0.0))
    add_box("r_leg", (0.14, 0.88, 0.15), (-0.11, 0.48, 0.0))
    add_box("l_foot", (0.14, 0.09, 0.24), (0.11, 0.05, 0.05))
    add_box("r_foot", (0.14, 0.09, 0.24), (-0.11, 0.05, 0.05))

    merge = geo_node.createNode("merge", "humanoid_parts")
    for idx, p in enumerate(parts):
        merge.setInput(idx, p)

    vdb = geo_node.createNode("vdbfrompolygons", "humanoid_vdb")
    vdb.setInput(0, merge)
    vdb.parm("voxelsize").set(vdb_voxel)

    reshape = geo_node.createNode("vdbreshapesdf", "humanoid_close")
    reshape.setInput(0, vdb)
    reshape.parm("operation").set("close")
    _set_parm_if_exists(reshape, "voxeloffset", 1.5)

    conv = geo_node.createNode("convertvdb", "humanoid_poly")
    conv.setInput(0, reshape)
    conv.parm("conversion").set("poly")

    rest_null = geo_node.createNode("null", "OUT_REST_GEO")
    rest_null.setInput(0, conv)
    return rest_null


def _build_canonical_skeleton_sop(geo_node: Any) -> Any:
    """Create the 22-joint canonical KineFX biped skeleton via Python SOP."""
    py_sop = geo_node.createNode("python", "canonical_biped_skel")
    joints_literal = repr(CANONICAL_BIPED_JOINTS)
    code = f"""import hou
geo = hou.pwd().geometry()
geo.clear()
name_attrib = geo.addAttrib(hou.attribType.Point, "name", "")
joints = {joints_literal}
pts = {{}}
for jname, parent, pos in joints:
    pt = geo.createPoint()
    pt.setPosition(pos)
    pt.setAttribValue(name_attrib, jname)
    pts[jname] = pt
for jname, parent, _ in joints:
    if parent is not None and parent in pts:
        poly = geo.createPolygon(is_closed=False)
        poly.addVertex(pts[parent])
        poly.addVertex(pts[jname])
"""
    py_sop.parm("python").set(code)

    rigdoc = geo_node.createNode("kinefx::rigdoctor", "rigdoctor_init")
    rigdoc.setInput(0, py_sop)
    _set_parm_if_exists(rigdoc, "inittransforms", 1)
    _set_parm_if_exists(rigdoc, "sanitizenames", 1)

    skel_null = geo_node.createNode("null", "OUT_CAPTURE_POSE")
    skel_null.setInput(0, rigdoc)
    return skel_null


def measure_four_bone_sparsity(captured_geo: Any, threshold: float = 0.01) -> dict[str, float]:
    """Compute fraction of captured vertices with <= 4 active boneCapture influences (> threshold)."""
    pts = captured_geo.points()
    if not pts:
        return {"points": 0, "skin_sparsity_4bone": 0.0, "avg_influences": 0.0}

    attr = captured_geo.findPointAttrib("boneCapture")
    if attr is None:
        return {"points": len(pts), "skin_sparsity_4bone": 0.0, "avg_influences": 0.0}

    le4 = 0
    total_inf = 0
    for pt in pts:
        val = pt.attribValue(attr)
        # Houdini boneCapture is an index-pair tuple: (idx0, w0, idx1, w1, ...); unused slots have idx == -1.0
        if isinstance(val, dict):
            active = sum(1 for k, w in val.items() if int(k) >= 0 and float(w) > threshold)
        elif isinstance(val, (tuple, list)):
            active = sum(
                1
                for i in range(0, len(val) - 1, 2)
                if float(val[i]) >= 0.0 and float(val[i + 1]) > threshold
            )
        else:
            active = 0
        if active <= 4:
            le4 += 1
        total_inf += active

    n = len(pts)
    return {
        "points": n,
        "skin_sparsity_4bone": round(le4 / n, 6),
        "avg_influences": round(total_inf / n, 4),
    }


def verify_apex_graph_template() -> dict[str, Any]:
    """Programmatically build and compile an apex.Graph() transform template in H22."""
    import apex

    g = apex.Graph()
    root_n = g.addNode("root_ctrl", "TransformObject")
    spine_n = g.addNode("spine_ctrl", "TransformObject")
    head_n = g.addNode("head_ctrl", "TransformObject")
    eye_n = g.addNode("eye_lookat_ctrl", "TransformObject")

    def out_xform(node_id: int) -> int:
        for pid in g.getOutputPorts(node_id):
            if g.portName(pid) == "xform":
                return pid
        return g.getOutputPorts(node_id)[0]

    g.addWire(out_xform(root_n), g.getPort(spine_n, "parent"))
    g.addWire(out_xform(spine_n), g.getPort(head_n, "parent"))
    g.addWire(out_xform(head_n), g.getPort(eye_n, "parent"))

    g.compileProgram()
    errs = [str(e) for e in g.errors()]
    nodes = list(g.allNodes())
    return {
        "graph_nodes": len(nodes),
        "graph_compile_errors": errs,
    }


def parse_components(raw: str | list[str] | tuple[str, ...] | None) -> list[str]:
    if raw is None:
        return list(ALL_COMPONENTS)
    parts = [p.strip() for p in raw.split(",") if p.strip()] if isinstance(raw, str) else [str(p).strip() for p in raw if str(p).strip()]
    unknown = [p for p in parts if p not in ALL_COMPONENTS]
    if unknown:
        raise ValueError(f"Unknown APEX component(s): {unknown}. Valid: {list(ALL_COMPONENTS)}")
    return parts


def _wire_modular_components(
    geo_node: Any,
    pack_node: Any,
    components: list[str],
) -> tuple[Any, list[dict[str, Any]]]:
    """Chain requested APEX 3.0 + RigScript 2.0 + mapcharacter nodes cleanly after packcharacter."""
    cur = pack_node
    cur_out_idx = 0
    records: list[dict[str, Any]] = []

    arc_map = {
        "fk_base": ("fktransform", "arc_fk_base"),
        "biped_ikfk": ("biped", "arc_biped_ikfk"),
        "ribbon_spine": ("spine", "arc_ribbon_spine"),
        "reverse_foot": ("reversefoot", "arc_reverse_foot"),
    }

    for comp in components:
        if comp in arc_map:
            src_val, node_name = arc_map[comp]
            node = geo_node.createNode("apex::autorigcomponent::3.0", node_name)
            node.setInput(0, cur, cur_out_idx)
            _set_parm_if_exists(node, "componentsource", src_val)
            cur = node
            cur_out_idx = 0
            records.append({"component": comp, "node_type": "apex::autorigcomponent::3.0", "source": src_val, "path": node.path()})
        elif comp == "head_eye_lookat":
            node = geo_node.createNode("apex::rigscriptcomponent::2.0", "rsc_head_eye_lookat")
            # apex::rigscriptcomponent::2.0 receives CharacterStream on input 1 and emits it on output 1
            node.setInput(1, cur, cur_out_idx)
            _set_parm_if_exists(node, "componentsource", "__SNIPPET__")
            _set_parm_if_exists(node, "componentname", "head_eye_lookat")
            _set_parm_if_exists(node, "inputrigname", "Base.rig")
            cur = node
            cur_out_idx = 1
            records.append(
                {
                    "component": comp,
                    "node_type": "apex::rigscriptcomponent::2.0",
                    "source": "__SNIPPET__",
                    "path": node.path(),
                }
            )

    mapchar = geo_node.createNode("apex::mapcharacter", "apex_mapcharacter")
    mapchar.setInput(0, cur, cur_out_idx)
    _set_parm_if_exists(mapchar, "rigpath", "Base.rig")
    _set_parm_if_exists(mapchar, "skeletonpath", "Base.skel")
    _set_parm_if_exists(mapchar, "leftarmjoints", "LeftArm LeftForeArm LeftHand")
    _set_parm_if_exists(mapchar, "rightarmjoints", "RightArm RightForeArm RightHand")
    _set_parm_if_exists(mapchar, "leftlegjoints", "LeftUpLeg LeftLeg LeftFoot")
    _set_parm_if_exists(mapchar, "rightlegjoints", "RightUpLeg RightLeg RightFoot")

    out_null = geo_node.createNode("null", "OUT_APEX_CHARACTER")
    out_null.setInput(0, mapchar)
    return out_null, records


def _export_strict_usdskel(
    rest_geo_path: str,
    capture_pose_path: str,
    anim_pose_path: str,
    usda_out: pathlib.Path,
) -> dict[str, Any]:
    """Export UsdSkel via LOP kinefx::sopcharacterimport -> configurelayer -> usd_rop and run usdchecker --strict."""
    import hou

    stage = hou.node("/stage")
    for child in list(stage.children()):
        child.destroy()

    imp = stage.createNode("kinefx::sopcharacterimport", "character_import")
    imp.parm("restgeopath").set(rest_geo_path)
    imp.parm("captureposepath").set(capture_pose_path)
    imp.parm("animposepath").set(anim_pose_path)
    _set_parm_if_exists(imp, "setprimpath", 1)
    _set_parm_if_exists(imp, "primpath", "/Character")

    cfg = stage.createNode("configurelayer", "configure_defaultprim")
    cfg.setInput(0, imp)
    _set_parm_if_exists(cfg, "setdefaultprim", 1)
    _set_parm_if_exists(cfg, "defaultprim", "/Character")
    _set_parm_if_exists(cfg, "setupaxis", 1)
    _set_parm_if_exists(cfg, "upaxis", "Y")
    _set_parm_if_exists(cfg, "setmetersperunit", 1)
    _set_parm_if_exists(cfg, "metersperunit", 1.0)

    rop = stage.createNode("usd_rop", "export_usdskel")
    rop.setInput(0, cfg)
    rop.parm("lopoutput").set(str(usda_out))
    _set_parm_if_exists(rop, "savestyle", "flattenalllayers")
    rop.parm("execute").pressButton()

    lop_errors = list(imp.errors()) + list(cfg.errors()) + list(rop.errors())

    chk = subprocess.run(
        [str(USDCHECKER_BIN), "--strict", str(usda_out)],
        capture_output=True,
        text=True,
        check=False,
    )
    return {
        "usda_path": str(usda_out),
        "lop_errors": lop_errors,
        "usdchecker_rc": chk.returncode,
        "usdchecker_stdout": chk.stdout.strip(),
        "usdchecker_stderr": chk.stderr.strip(),
    }


def build_composable_apex_rig(
    out_dir: str | pathlib.Path,
    profile: str = "default_mid",
    components: str | list[str] | tuple[str, ...] | None = None,
    mesh_path: str | None = None,
    skeleton_path: str | None = None,
) -> dict[str, Any]:
    """Run the full headless Houdini 22.0.429 composable APEX auto-rig pipeline."""
    import hou

    if profile not in BIHARMONIC_PROFILES:
        raise ValueError(f"Unknown profile {profile!r}. Choose from {list(BIHARMONIC_PROFILES)}")
    prof = BIHARMONIC_PROFILES[profile]
    enabled = parse_components(components)

    out_path = pathlib.Path(out_dir).expanduser().resolve()
    out_path.mkdir(parents=True, exist_ok=True)

    hou.hipFile.clear(suppress_save_prompt=True)
    obj = hou.node("/obj")
    geo_node = obj.createNode("geo", "apex_autorig")

    # 1. Rest mesh + 22-joint canonical skeleton through kinefx::rigdoctor(inittransforms=1)
    if mesh_path:
        rest_node = geo_node.createNode("file", "input_mesh")
        rest_node.parm("file").set(str(pathlib.Path(mesh_path).expanduser().resolve()))
    else:
        rest_node = _build_watertight_humanoid_sop(geo_node, prof["vdb_voxel"])

    if skeleton_path:
        skel_file = geo_node.createNode("file", "input_skeleton")
        skel_file.parm("file").set(str(pathlib.Path(skeleton_path).expanduser().resolve()))
        rigdoc = geo_node.createNode("kinefx::rigdoctor", "rigdoctor_init")
        rigdoc.setInput(0, skel_file)
        _set_parm_if_exists(rigdoc, "inittransforms", 1)
        _set_parm_if_exists(rigdoc, "sanitizenames", 1)
        skel_node = geo_node.createNode("null", "OUT_CAPTURE_POSE")
        skel_node.setInput(0, rigdoc)
    else:
        skel_node = _build_canonical_skeleton_sop(geo_node)

    # 2. 3-input kinefx::jointcapturebiharmonic (0=RestGeo, 1=CapturePose, 2=AnimPose)
    capture = geo_node.createNode("kinefx::jointcapturebiharmonic", "biharmonic_capture")
    capture.setInput(0, rest_node)
    capture.setInput(1, skel_node)
    capture.setInput(2, skel_node)
    _set_parm_if_exists(capture, "scale", prof["tet_scale"])
    _set_parm_if_exists(capture, "maxtetscale", prof["max_tet"])

    captured_null = geo_node.createNode("null", "OUT_CAPTURED_GEO")
    captured_null.setInput(0, capture)
    captured_null.cook(force=True)
    capture_errors = list(capture.errors()) + list(captured_null.errors())
    sparsity = measure_four_bone_sparsity(captured_null.geometry(), threshold=0.01)

    # 3. Packed APEX character via apex::packcharacter ports 1, 2, 3
    pack = geo_node.createNode("apex::packcharacter", "apex_pack_character")
    pack.setInput(1, captured_null)
    pack.setInput(2, skel_node)
    pack.setInput(3, skel_node)
    _set_parm_if_exists(pack, "charname", "Character")
    _set_parm_if_exists(pack, "addbaserig", 1)
    pack.cook(force=True)
    pack_errors = list(pack.errors())
    pack_prims = len(pack.geometry().prims())

    # 4. Modular APEX 3.0 + RigScript 2.0 + mapcharacter stack
    final_apex_null, comp_records = _wire_modular_components(geo_node, pack, enabled)
    final_apex_null.cook(force=True)
    mapchar_node = geo_node.node("apex_mapcharacter")
    mapchar_errors = list(mapchar_node.errors()) if mapchar_node is not None else ["missing apex_mapcharacter"]
    comp_errors: dict[str, list[str]] = {}
    for rec in comp_records:
        n = hou.node(rec["path"])
        errs = list(n.errors()) if n is not None else ["missing"]
        if errs:
            comp_errors[rec["component"]] = errs

    # 5. Programmatic apex.Graph() transform-template verification
    graph_info = verify_apex_graph_template()

    # 6. Export .bgeo.sc, .hip, and strict UsdSkel .usda
    bgeo_path = out_path / "character_apex.bgeo.sc"
    final_apex_null.geometry().saveToFile(str(bgeo_path))
    final_prims = len(final_apex_null.geometry().prims())

    usda_path = out_path / "character.usda"
    usd_info = _export_strict_usdskel(
        rest_geo_path=captured_null.path(),
        capture_pose_path=skel_node.path(),
        anim_pose_path=skel_node.path(),
        usda_out=usda_path,
    )

    hip_path = out_path / "character.hip"
    hou.hipFile.save(str(hip_path))

    manifest: dict[str, Any] = {
        "houdini_version": hou.applicationVersionString(),
        "profile": profile,
        "vdb_voxel": prof["vdb_voxel"],
        "tet_scale": prof["tet_scale"],
        "max_tet": prof["max_tet"],
        "enabled_components": enabled,
        "component_nodes": comp_records,
        "component_errors": comp_errors,
        "mapcharacter_cooked": len(mapchar_errors) == 0,
        "mapcharacter_errors": mapchar_errors,
        "capture_errors": capture_errors,
        "apex_pack_errors": pack_errors,
        "apex_packed_prims": max(pack_prims, final_prims),
        "captured_points": sparsity["points"],
        "skin_sparsity_4bone": sparsity["skin_sparsity_4bone"],
        "skin_weight_threshold": 0.01,
        "avg_influences": sparsity["avg_influences"],
        "graph_nodes": graph_info["graph_nodes"],
        "graph_compile_errors": graph_info["graph_compile_errors"],
        "hip_path": str(hip_path),
        "bgeo_path": str(bgeo_path),
        "usda_path": usd_info["usda_path"],
        "lop_errors": usd_info["lop_errors"],
        "usdchecker_rc": usd_info["usdchecker_rc"],
        "usdchecker_stdout": usd_info["usdchecker_stdout"],
        "usdchecker_stderr": usd_info["usdchecker_stderr"],
    }

    manifest_path = out_path / "rig_manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="tools.mw_studio.apex_autorig_engine",
        description="Headless Houdini 22.0.429 Composable APEX Auto-Rigging Engine",
    )
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build", help="Build modular APEX rig and export strict UsdSkel")
    b.add_argument("--profile", choices=sorted(BIHARMONIC_PROFILES), default="default_mid")
    b.add_argument(
        "--components",
        default=",".join(ALL_COMPONENTS),
        help=f"Comma-separated component stack ({','.join(ALL_COMPONENTS)})",
    )
    b.add_argument("--mesh", default=None, help="Optional input mesh path (.bgeo.sc/.obj/.fbx)")
    b.add_argument("--skeleton", default=None, help="Optional input KineFX skeleton path")
    b.add_argument("--out-dir", required=True, help="Output directory for .hip, .bgeo.sc, .usda, rig_manifest.json")
    ns = ap.parse_args(argv)

    if ns.cmd == "build":
        res = build_composable_apex_rig(
            out_dir=ns.out_dir,
            profile=ns.profile,
            components=ns.components,
            mesh_path=ns.mesh,
            skeleton_path=ns.skeleton,
        )
        print(json.dumps(res, indent=2))
        if res["capture_errors"] or res["apex_pack_errors"] or res["graph_compile_errors"] or res["usdchecker_rc"] != 0:
            return 1
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
