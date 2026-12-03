"""Live Houdini 22.0.429 schema prober, Crucible FTS5 recipe lookup & clean-reload domain verifiers."""

from __future__ import annotations

import contextlib
import math
import sqlite3
from pathlib import Path
from typing import Any

from tools.mw_studio.h22_render import _run_usdchecker
from tools.mw_studio.mtlx_author import audit_stage_mtlx

DEFAULT_KNOWLEDGE_DB = Path("/home/tushita/lab/knowledge-courses/_index.sqlite")


def probe_node_schema(category: str, node_type: str) -> dict[str, Any]:
    """Probe live Houdini 22.0.429 node type & parameter metadata so agents never hallucinate parms."""
    import hou

    cat_map = {
        "sop": hou.sopNodeTypeCategory,
        "lop": hou.lopNodeTypeCategory,
        "obj": hou.objNodeTypeCategory,
        "dop": hou.dopNodeTypeCategory,
        "rop": hou.ropNodeTypeCategory,
        "vop": hou.vopNodeTypeCategory,
        "cop": hou.copNodeTypeCategory,
    }
    fn = cat_map.get(str(category or "sop").strip().lower())
    if fn is None:
        return {"ok": False, "exists": False, "error": f"Unknown category: {category}"}

    cat_obj = fn()
    nt = cat_obj.nodeTypes().get(node_type)
    if nt is None:
        base = node_type.split("::", 1)[0].lower()
        alts = [k for k in sorted(cat_obj.nodeTypes().keys()) if base in k.lower()][:8]
        return {
            "ok": True,
            "exists": False,
            "category": category,
            "node_type": node_type,
            "alternatives": alts,
            "parms": {},
        }

    ptg = nt.parmTemplateGroup()
    parms: dict[str, dict[str, Any]] = {}

    def _walk(templates: Any) -> None:
        for t in templates:
            if hasattr(t, "parmTemplates"):
                _walk(t.parmTemplates())
            name = t.name() if hasattr(t, "name") else ""
            if not name or name in parms:
                continue
            info: dict[str, Any] = {
                "label": t.label() if hasattr(t, "label") else name,
                "type": str(t.type()).split(".")[-1] if hasattr(t, "type") else "Unknown",
            }
            if hasattr(t, "defaultValue"):
                with contextlib.suppress(Exception):
                    dv = t.defaultValue()
                    info["default"] = list(dv) if isinstance(dv, tuple) else dv
            if hasattr(t, "menuItems"):
                with contextlib.suppress(Exception):
                    mi = list(t.menuItems())
                    if mi:
                        info["menu_items"] = mi[:16]
            parms[name] = info

    _walk(ptg.entries())
    return {
        "ok": True,
        "exists": True,
        "houdini_version": hou.applicationVersionString(),
        "category": category,
        "node_type": node_type,
        "label": nt.description(),
        "parm_count": len(parms),
        "parms": parms,
    }


def query_crucible_recipes(query: str, *, limit: int = 5, db_path: Path = DEFAULT_KNOWLEDGE_DB) -> list[dict[str, Any]]:
    """Query Crucible-verified Houdini 22 recipes from `~/lab/knowledge-courses/_index.sqlite` FTS5."""
    if not db_path.is_file() or not str(query or "").strip():
        return []
    safe_q = " ".join(tok for tok in str(query).replace('"', " ").split() if tok.isalnum() or "_" in tok)
    if not safe_q:
        return []
    try:
        con = sqlite3.connect(str(db_path))
        con.row_factory = sqlite3.Row
        cols = [r["name"] for r in con.execute("PRAGMA table_info(docs_meta)").fetchall()]
        title_col = "title" if "title" in cols else ("path" if "path" in cols else cols[0])
        path_col = "path" if "path" in cols else title_col
        rows = con.execute(
            f"""
            SELECT m.{title_col} AS title, m.{path_col} AS path
            FROM docs_fts f
            JOIN docs_meta m ON m.rowid = f.rowid
            WHERE docs_fts MATCH ?
            LIMIT ?
            """,
            (safe_q, max(1, int(limit))),
        ).fetchall()
        con.close()
        return [{"title": str(r["title"]), "path": str(r["path"])} for r in rows]
    except Exception:  # noqa: BLE001
        return []


def verify_hda_clean_reload(
    hda_file: str | Path,
    node_type_name: str,
    parm_sweep: dict[str, list[Any]],
) -> dict[str, Any]:
    """Wipe scene, install `.hda` fresh, instantiate node, and sweep parameters verifying 0 cook errors."""
    import hou

    hp = Path(hda_file).resolve()
    if not hp.is_file():
        return {"ok": False, "error": f"HDA file not found: {hp}", "samples": []}

    hou.hipFile.clear(suppress_save_prompt=True)
    hou.hda.installFile(str(hp))

    geo = hou.node("/obj").createNode("geo", "verify_hda_reload", run_init_scripts=False)
    inst = geo.createNode(node_type_name, "fresh_inst")
    if inst is None:
        return {"ok": False, "error": f"Failed to instantiate HDA type {node_type_name}", "samples": []}

    samples: list[dict[str, Any]] = []
    all_errors: list[str] = []

    sweep_keys = list(parm_sweep.keys())
    if not sweep_keys:
        sweep_runs = [{}]
    else:
        n_runs = max(len(v) for v in parm_sweep.values())
        sweep_runs = [
            {k: parm_sweep[k][min(i, len(parm_sweep[k]) - 1)] for k in sweep_keys}
            for i in range(n_runs)
        ]

    for run_parms in sweep_runs:
        for pname, pval in run_parms.items():
            p = inst.parm(pname)
            if p is None:
                all_errors.append(f"Missing promoted parm: {pname}")
                continue
            p.set(pval)
        inst.cook(force=True)
        errs = list(inst.errors())
        all_errors.extend(errs)
        g = inst.geometry()
        bb = g.boundingBox() if g is not None else None
        bsize = [round(float(bb.sizevec()[i]), 4) for i in range(3)] if bb is not None else [0.0, 0.0, 0.0]
        samples.append(
            {
                "parms": run_parms,
                "points": len(g.points()) if g is not None else 0,
                "prims": len(g.prims()) if g is not None else 0,
                "bbox_size": bsize,
                "errors": errs,
            }
        )

    ok = len(all_errors) == 0 and all(s["prims"] > 0 for s in samples)
    return {
        "ok": ok,
        "hda_file": str(hp),
        "node_type": node_type_name,
        "samples": samples,
        "errors": all_errors,
    }


def verify_solaris_stage(usd_path: str | Path) -> dict[str, Any]:
    """Run strict OpenUSD `usdchecker --strict` and Houdini 22 MaterialX audit on a USD stage."""
    p = Path(usd_path).resolve()
    if not p.is_file():
        return {"ok": False, "usdchecker_ok": False, "mtlx_ok": False, "error": f"USD not found: {p}"}
    chk_ok, chk_msg = _run_usdchecker(p)
    mtlx = audit_stage_mtlx(p)
    mtlx_ok = bool(mtlx.get("ok"))
    return {
        "ok": bool(chk_ok and mtlx_ok),
        "usd_path": str(p),
        "usdchecker_ok": bool(chk_ok),
        "usdchecker_message": chk_msg,
        "mtlx_ok": mtlx_ok,
        "mtlx_summary": mtlx,
    }


def verify_sim_frames(sim_node_path: str, *, frames: tuple[int, ...] = (1, 12, 24, 48)) -> dict[str, Any]:
    """Step a Houdini sim node across frames and verify frame-1 reset stability + finite geometry."""
    import hou

    node = hou.node(sim_node_path)
    if node is None:
        return {"ok": False, "error": f"Sim node not found: {sim_node_path}", "frames": []}

    records: list[dict[str, Any]] = []
    errors: list[str] = []

    def _eval_frame(f: int) -> dict[str, Any]:
        hou.setFrame(f)
        node.cook(force=True)
        errs = list(node.errors())
        errors.extend(errs)
        g = node.geometry()
        pts = len(g.points()) if g is not None else 0
        finite = True
        if g is not None and pts > 0:
            p0 = g.points()[0].position()
            finite = all(math.isfinite(float(p0[i])) for i in range(3))
        return {"frame": f, "points": pts, "finite": finite, "errors": errs}

    for f in frames:
        records.append(_eval_frame(f))
    # Frame-1 reset check
    reset_rec = _eval_frame(frames[0])
    reset_ok = reset_rec["points"] == records[0]["points"] and reset_rec["finite"]
    return {
        "ok": len(errors) == 0 and all(r["finite"] and r["points"] > 0 for r in records) and reset_ok,
        "frames": records,
        "frame1_reset_ok": reset_ok,
        "errors": errors,
    }
