"""Isolated Houdini 22 verifying builder sandbox (`_agent_runs/<run_id>/`) integrated with `JobRunner`.

Executes procedural SOP/HDA, VEX velocity field, kitbash packer, and Solaris USD builds inside
disposable per-run directories with:
- Live `hou.nodeType()` schema probing + Crucible H22 knowledge injection
- `@Asset` OpenUSD vault lookup from `library.sqlite`
- Clean-reload domain verification (HDA fresh-instance parm sweep + strict `usdchecker` + MTLX audit)
- Auto-framed neutral-lit Karma XPU proof PNG
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from tools.mw_studio.h22_creative_presets import (
    build_parametric_monolith_subnet,
    build_procedural_packer,
    build_velocity_field_sop,
)
from tools.mw_studio.h22_render import _compute_extents_m, _render_single_karma
from tools.mw_studio.h22_verifiers import (
    probe_node_schema,
    query_crucible_recipes,
    verify_hda_clean_reload,
    verify_solaris_stage,
)
from tools.mw_studio.job_runner import DEFAULT_LIBRARY_ROOT, JobRunner, JobStore, StepContext
from tools.mw_studio.mtlx_author import PbrMaterialSpec, author_pbr_material


def _safe_name(raw: str, fallback: str = "mw_asset") -> str:
    clean = re.sub(r"[^A-Za-z0-9_]+", "_", str(raw or "").strip().lower()).strip("_")
    if not clean:
        clean = fallback
    if clean[0].isdigit():
        clean = f"mw_{clean}"
    return clean


def resolve_vault_asset(library_root: str | Path, query: str) -> dict[str, Any] | None:
    """Resolve an `@Asset` mention against `library.sqlite` (by asset_id or name)."""
    lib = Path(library_root).resolve()
    db_p = lib / "_index" / "library.sqlite"
    if not db_p.is_file():
        return None
    q = str(query or "").strip().lstrip("@")
    if not q:
        return None
    try:
        con = sqlite3.connect(str(db_p))
        con.row_factory = sqlite3.Row
        row = con.execute(
            """
            SELECT asset_id, collection, category, name, root_usd, extents_json, thumb_png
            FROM assets
            WHERE asset_id = ? OR lower(name) = lower(?) OR lower(name) LIKE lower(?)
            ORDER BY CASE WHEN asset_id = ? THEN 0 WHEN lower(name) = lower(?) THEN 1 ELSE 2 END
            LIMIT 1
            """,
            (q, q, f"%{q}%", q, q),
        ).fetchone()
        con.close()
        if row is None:
            return None
        return {
            "asset_id": row["asset_id"],
            "collection": row["collection"],
            "category": row["category"],
            "name": row["name"],
            "root_usd": row["root_usd"],
            "thumb_png": row["thumb_png"],
        }
    except Exception:  # noqa: BLE001
        return None


def export_sop_geo_to_usd(
    sop_geo: Any,
    out_usda: Path,
    *,
    prim_name: str = "GeneratedAsset",
    rgb: tuple[float, float, float] = (0.56, 0.54, 0.50),
) -> Path:
    """Write a Houdini `hou.Geometry` to a clean, strict-`usdchecker` OpenUSD component with MaterialX."""
    from pxr import Gf, Kind, Sdf, Usd, UsdGeom, UsdShade, Vt

    out_usda.parent.mkdir(parents=True, exist_ok=True)
    if out_usda.exists():
        out_usda.unlink()

    stage = Usd.Stage.CreateNew(str(out_usda))
    UsdGeom.SetStageUpAxis(stage, UsdGeom.Tokens.y)
    UsdGeom.SetStageMetersPerUnit(stage, 1.0)
    stage.SetTimeCodesPerSecond(24.0)

    safe_root = _safe_name(prim_name, "GeneratedAsset").title().replace("_", "")
    if not safe_root or safe_root[0].isdigit():
        safe_root = f"Asset{safe_root}"

    root_xf = UsdGeom.Xform.Define(stage, f"/{safe_root}")
    stage.SetDefaultPrim(root_xf.GetPrim())
    Usd.ModelAPI(root_xf.GetPrim()).SetKind(Kind.Tokens.component)
    UsdGeom.Scope.Define(stage, f"/{safe_root}/geo")
    UsdGeom.Scope.Define(stage, f"/{safe_root}/Materials")

    pts = [Gf.Vec3f(float(p.position()[0]), float(p.position()[1]), float(p.position()[2])) for p in sop_geo.points()]
    fvc: list[int] = []
    fvi: list[int] = []
    uvs: list[Gf.Vec2f] = []
    uv_vtx = sop_geo.findVertexAttrib("uv")
    uv_pt = sop_geo.findPointAttrib("uv")

    for prim in sop_geo.prims():
        verts = prim.vertices()
        if len(verts) < 3:
            continue
        fvc.append(len(verts))
        for v in verts:
            fvi.append(v.point().number())
            if uv_vtx is not None:
                uv = v.attribValue(uv_vtx)
                uvs.append(Gf.Vec2f(float(uv[0]), float(uv[1])))
            elif uv_pt is not None:
                uv = v.point().attribValue(uv_pt)
                uvs.append(Gf.Vec2f(float(uv[0]), float(uv[1])))

    mesh = UsdGeom.Mesh.Define(stage, f"/{safe_root}/geo/render")
    mesh.CreatePointsAttr(Vt.Vec3fArray(pts))
    mesh.CreateFaceVertexCountsAttr(Vt.IntArray(fvc))
    mesh.CreateFaceVertexIndicesAttr(Vt.IntArray(fvi))
    mesh.CreateSubdivisionSchemeAttr(UsdGeom.Tokens.none)
    mesh.CreateOrientationAttr(UsdGeom.Tokens.rightHanded)
    mesh.CreatePurposeAttr("render")

    if pts:
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        zs = [p[2] for p in pts]
        mesh.CreateExtentAttr(Vt.Vec3fArray([Gf.Vec3f(min(xs), min(ys), min(zs)), Gf.Vec3f(max(xs), max(ys), max(zs))]))

    if uvs and len(uvs) == len(fvi):
        pv = UsdGeom.PrimvarsAPI(mesh.GetPrim()).CreatePrimvar(
            "st", Sdf.ValueTypeNames.TexCoord2fArray, UsdGeom.Tokens.faceVarying
        )
        pv.Set(Vt.Vec2fArray(uvs))

    mat = author_pbr_material(
        stage,
        f"/{safe_root}/Materials/studio_stone",
        PbrMaterialSpec(name="studio_stone", fallback_rgb=rgb, roughness_default=0.58, metalness_default=0.0),
    )
    UsdShade.MaterialBindingAPI.Apply(mesh.GetPrim()).Bind(mat)
    stage.GetRootLayer().Save()
    return out_usda


def run_verified_build(
    library_root: str | Path = DEFAULT_LIBRARY_ROOT,
    *,
    prompt: str,
    domain: str = "sop_hda",
    hda_name: str = "mw_procedural_hda",
    velocity_preset: str = "swirl",
    asset_mentions: list[str] | None = None,
    render_preview: bool = True,
    preview_res: int = 320,
    preview_spp: int = 8,
    job_id: str | None = None,
) -> dict[str, Any]:
    """Execute an isolated, clean-reload-verified Houdini 22 build inside `_agent_runs/<run_id>/`."""
    import hou

    lib = Path(library_root).resolve()
    ts = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
    run_id = f"run_{ts}_{uuid.uuid4().hex[:6]}"
    run_dir = lib / "_agent_runs" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)

    store = JobStore(lib)
    runner = JobRunner(store)
    step_defs = [
        {"id": "probe_and_ground", "label": "Probe H22 Schema & Crucible Recipes"},
        {"id": "build_in_sandbox", "label": f"Build Isolated H22 Network ({domain})"},
        {"id": "clean_reload_verify", "label": "Clean-Reload Domain Verification"},
        {"id": "karma_preview", "label": "Render Karma XPU Proof Preview"},
    ]
    if job_id and store.get_job(job_id) is not None:
        jid = job_id
    else:
        jid = store.create_job(
            kind="h22_studio_build",
            title=f"H22 Studio Build · {domain}",
            steps=step_defs,
            meta={"run_id": run_id, "domain": domain, "prompt": prompt[:180]},
            job_id=job_id,
        )["id"]

    state: dict[str, Any] = {
        "run_id": run_id,
        "run_dir": str(run_dir),
        "domain": domain,
        "prompt": prompt,
        "hda_file": "",
        "showcase_hip": "",
        "preview_usd": "",
        "karma_preview_png": "",
        "resolved_assets": [],
        "crucible_recipes": [],
        "schema_probe": {},
        "verification": {},
    }

    safe_hda = _safe_name(hda_name, "mw_procedural_hda")

    def _step_probe(ctx: StepContext) -> dict[str, Any]:
        ctx.log("Probing live Houdini 22.0.429 SOP schema & querying Crucible FTS5 recipes")
        state["schema_probe"] = probe_node_schema("Sop", "copytopoints::2.0")
        state["crucible_recipes"] = query_crucible_recipes(prompt or domain, limit=4)
        for m in asset_mentions or []:
            found = resolve_vault_asset(lib, m)
            if found:
                state["resolved_assets"].append(found)
        ctx.log(f"Found {len(state['crucible_recipes'])} Crucible recipe(s), {len(state['resolved_assets'])} @Asset(s)")
        return {"recipes": len(state["crucible_recipes"]), "assets": len(state["resolved_assets"])}

    def _step_build(ctx: StepContext) -> dict[str, Any]:
        hou.hipFile.clear(suppress_save_prompt=True)
        showcase_hip = run_dir / f"{safe_hda}_showcase.hip"
        preview_usd = run_dir / "preview.usda"

        if domain == "vex_velocity":
            vres = build_velocity_field_sop(velocity_preset, keep_network=True)
            out_node = hou.node(f"{vres['node_path']}/OUT_VEL")
            export_sop_geo_to_usd(out_node.geometry(), preview_usd, prim_name=f"Vel_{velocity_preset}")
            hou.hipFile.save(str(showcase_hip))
            state["showcase_hip"] = str(showcase_hip)
            state["preview_usd"] = str(preview_usd)
            state["verification"]["velocity"] = vres
            ctx.log(f"Built VEX velocity preset '{velocity_preset}' ({vres['point_count']} pts, speed={vres['mean_speed']})")
            return vres

        if domain == "kitbash_packer":
            pres = build_procedural_packer(keep_network=True)
            out_node = hou.node(f"{pres['node_path']}/OUT_PACKED")
            export_sop_geo_to_usd(out_node.geometry(), preview_usd, prim_name="ProceduralPacker")
            hou.hipFile.save(str(showcase_hip))
            state["showcase_hip"] = str(showcase_hip)
            state["preview_usd"] = str(preview_usd)
            state["verification"]["packer"] = pres
            ctx.log(f"Built procedural packer ({pres['prim_count']} prims)")
            return pres

        # Default primary domain: Procedural SOP + Reusable HDA
        hda_path = run_dir / f"{safe_hda}.hda"
        geo = hou.node("/obj").createNode("geo", f"{safe_hda}_showcase", run_init_scripts=False)
        sub, parms_spec = build_parametric_monolith_subnet(geo, subnet_name=f"{safe_hda}_net")

        hda = sub.createDigitalAsset(
            name=safe_hda,
            hda_file_name=str(hda_path),
            description=f"MW Studio · {safe_hda}",
            min_num_inputs=0,
            max_num_inputs=0,
        )
        defn = hda.type().definition()
        ptg = defn.parmTemplateGroup()
        for pname, pcfg in parms_spec.items():
            if ptg.find(pname) is None:
                ptg.append(
                    hou.FloatParmTemplate(
                        pname,
                        str(pcfg["label"]),
                        1,
                        default_value=(float(pcfg["default"]),),
                        min=float(pcfg["min"]),
                        max=float(pcfg["max"]),
                    )
                )
        defn.setParmTemplateGroup(ptg)
        for pname, pcfg in parms_spec.items():
            hda.parm(pname).set(float(pcfg["default"]))
        defn.updateFromNode(hda)
        defn.save(str(hda_path))

        out_null = geo.createNode("null", "OUT_SHOWCASE")
        out_null.setInput(0, hda)
        out_null.setDisplayFlag(True)
        out_null.setRenderFlag(True)
        export_sop_geo_to_usd(out_null.geometry(), preview_usd, prim_name=safe_hda)
        hou.hipFile.save(str(showcase_hip))

        state["hda_file"] = str(hda_path)
        state["showcase_hip"] = str(showcase_hip)
        state["preview_usd"] = str(preview_usd)
        ctx.log(f"Saved reusable HDA {hda_path.name} and showcase {showcase_hip.name}")
        return {"hda_file": str(hda_path), "showcase_hip": str(showcase_hip), "preview_usd": str(preview_usd)}

    def _step_verify(ctx: StepContext) -> dict[str, Any]:
        sol_res = verify_solaris_stage(Path(state["preview_usd"]))
        state["verification"]["solaris"] = sol_res
        if not sol_res["ok"]:
            raise RuntimeError(f"Solaris/usdchecker verification failed: {sol_res}")
        ctx.log("Solaris preview USD passed usdchecker --strict and MaterialX audit")

        if state["hda_file"]:
            sweep = verify_hda_clean_reload(
                state["hda_file"],
                safe_hda,
                {"base_width": [1.5, 3.0, 5.0], "total_height": [3.0, 5.0, 7.5]},
            )
            state["verification"]["hda_sweep"] = sweep
            if not sweep["ok"]:
                raise RuntimeError(f"HDA clean-reload parameter sweep failed: {sweep}")
            ctx.log(f"HDA fresh-instance sweep PASS across {len(sweep['samples'])} parameter sets")
        return state["verification"]

    def _step_preview(ctx: StepContext) -> dict[str, Any]:
        if not render_preview:
            ctx.log("Skipping Karma XPU preview (render_preview=False)")
            return {"skipped": True}
        usd_p = Path(state["preview_usd"])
        out_png = run_dir / "karma_preview.png"
        ext = _compute_extents_m(usd_p)
        ok_k, msg_k = _render_single_karma(usd_p, ext, out_png, res=preview_res, spp=preview_spp)
        if not ok_k or not out_png.is_file():
            raise RuntimeError(f"Karma XPU preview failed: {msg_k}")
        state["karma_preview_png"] = str(out_png)
        ctx.log(f"Rendered Karma XPU proof preview ({out_png.stat().st_size} bytes)")
        return {"karma_preview_png": str(out_png), "bytes": out_png.stat().st_size}

    final_job = runner.run_steps(
        jid,
        [
            ("probe_and_ground", _step_probe),
            ("build_in_sandbox", _step_build),
            ("clean_reload_verify", _step_verify),
            ("karma_preview", _step_preview),
        ],
    )

    state["ok"] = final_job["status"] == "done"
    state["job_id"] = jid
    state["status"] = final_job["status"]
    state["error"] = final_job.get("error", "")
    (run_dir / "run_manifest.json").write_text(json.dumps(state, indent=2), encoding="utf-8")
    return state


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Isolated Houdini 22 Verifying Builder Sandbox")
    parser.add_argument("--library", default=str(DEFAULT_LIBRARY_ROOT))
    parser.add_argument("--prompt", required=True)
    parser.add_argument("--domain", choices=["sop_hda", "vex_velocity", "kitbash_packer"], default="sop_hda")
    parser.add_argument("--hda-name", default="mw_procedural_hda")
    parser.add_argument("--velocity-preset", choices=["crown", "swirl", "tendril", "orbital"], default="swirl")
    parser.add_argument("--no-preview", action="store_true", default=False)
    parser.add_argument("--job-id", default="")
    args = parser.parse_args(argv)

    rep = run_verified_build(
        args.library,
        prompt=args.prompt,
        domain=args.domain,
        hda_name=args.hda_name,
        velocity_preset=args.velocity_preset,
        render_preview=not args.no_preview,
        job_id=args.job_id or None,
    )
    print(json.dumps(rep, indent=2))
    return 0 if rep.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
