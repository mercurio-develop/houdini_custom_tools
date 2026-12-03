"""Read-only Houdini 22 NetworkBox-aware graph serializer, Stage Map, diagnostics & Auto-Docs.

Clean-room implementation (ported from mw-asset-factory stage 09).
Diagnostic skill concepts (NetworkBox-aware serialization, cook profiling, dead-node detection,
normal/attribute geometry audit, and dependency tracing) adapted with attribution from
Kazama-Suichiku/Houdini-Agent (MIT License).
"""

from __future__ import annotations

import argparse
import contextlib
import json
import re
import time
from collections import deque
from typing import Any

# Match VEX attribute references like `@v`, `v@Cd`, `f@pscale`, `i[]@nbrs`, `s@name`
VEX_ASSIGN_RE = re.compile(
    r"(?:(?:[vifspu234](?:\[\])?)?@([A-Za-z_][A-Za-z0-9_]*))(?:\.[xyzwrgbauv0-3]+)?\s*(?:[+\-*/%]?=)(?!=)"
)
VEX_ANY_RE = re.compile(r"(?:[vifspu234](?:\[\])?)?@([A-Za-z_][A-Za-z0-9_]*)")

BOX_ROLE_COLORS: dict[str, tuple[float, float, float]] = {
    "vex": (0.18, 0.42, 0.62),
    "sim": (0.64, 0.34, 0.16),
    "material": (0.46, 0.24, 0.56),
    "output": (0.18, 0.52, 0.34),
    "default": (0.28, 0.34, 0.42),
}


def _safe_eval_parm(parm: Any) -> Any:
    try:
        val = parm.eval()
        if isinstance(val, (int, float, str, bool)):
            return val
        return str(val)
    except Exception:  # noqa: BLE001
        return str(parm.rawValue())


def _non_default_parms(node: Any, max_parms: int = 24) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for parm in node.parms():
        if len(out) >= max_parms:
            break
        is_def = True
        with contextlib.suppress(Exception):
            is_def = bool(parm.isAtDefault())
        if is_def:
            continue
        pname = parm.name()
        val = _safe_eval_parm(parm)
        if isinstance(val, str) and len(val) > 400:
            val = val[:400] + "..."
        out[pname] = val
    return out


def _extract_vex_reads_writes(snippet: str) -> tuple[set[str], set[str]]:
    writes = set(VEX_ASSIGN_RE.findall(snippet))
    all_refs = set(VEX_ANY_RE.findall(snippet))
    # Any attribute referenced in a line where it appears on the RHS (or not exclusively as plain write)
    reads: set[str] = set()
    for line in snippet.splitlines():
        code = line.split("//", 1)[0]
        if "=" in code and "==" not in code and "!=" not in code and "<=" not in code and ">=" not in code:
            lhs, rhs = code.split("=", 1)
            reads.update(VEX_ANY_RE.findall(rhs))
            # Compound assignment `v@P += ...` also reads lhs
            if lhs.rstrip().endswith(("+", "-", "*", "/", "%")):
                reads.update(VEX_ANY_RE.findall(lhs))
        else:
            reads.update(VEX_ANY_RE.findall(code))
    # Exclude pure writes that aren't read
    reads = reads | (all_refs - writes)
    return writes, reads


def _topological_order(nodes: list[Any]) -> list[Any]:
    by_path = {n.path(): n for n in nodes}
    indeg: dict[str, int] = {p: 0 for p in by_path}
    children: dict[str, list[str]] = {p: [] for p in by_path}
    for n in nodes:
        p = n.path()
        for inp in n.inputs():
            if inp is not None and inp.path() in by_path:
                indeg[p] += 1
                children[inp.path()].append(p)

    q = deque(sorted(p for p, d in indeg.items() if d == 0))
    order: list[Any] = []
    while q:
        cur = q.popleft()
        order.append(by_path[cur])
        for nxt in sorted(children[cur]):
            indeg[nxt] -= 1
            if indeg[nxt] == 0:
                q.append(nxt)
    if len(order) < len(nodes):
        seen = {n.path() for n in order}
        for n in nodes:
            if n.path() not in seen:
                order.append(n)
    return order


def _build_stage_map(ordered_nodes: list[Any], box_by_node: dict[str, str], max_stages: int = 8) -> list[dict[str, Any]]:
    """Compress topological node chain into `<= max_stages` readable pipeline stages."""
    if not ordered_nodes:
        return []
    raw_groups: list[dict[str, Any]] = []
    for n in ordered_nodes:
        bname = box_by_node.get(n.path(), "")
        tname = n.type().name()
        label = bname or f"{tname}: {n.name()}"
        if raw_groups and bname and raw_groups[-1]["box"] == bname:
            raw_groups[-1]["nodes"].append(n.name())
        else:
            raw_groups.append(
                {
                    "title": label,
                    "box": bname,
                    "nodes": [n.name()],
                    "types": [tname],
                }
            )
    # Merge adjacent non-box groups if total exceeds max_stages
    while len(raw_groups) > max_stages:
        merged = False
        for i in range(len(raw_groups) - 1):
            if not raw_groups[i]["box"] and not raw_groups[i + 1]["box"]:
                raw_groups[i]["nodes"].extend(raw_groups[i + 1]["nodes"])
                raw_groups[i]["types"].extend(raw_groups[i + 1]["types"])
                raw_groups[i]["title"] = f"{raw_groups[i]['nodes'][0]} → {raw_groups[i]['nodes'][-1]}"
                raw_groups.pop(i + 1)
                merged = True
                break
        if not merged:
            raw_groups[-2]["nodes"].extend(raw_groups[-1]["nodes"])
            raw_groups[-2]["types"].extend(raw_groups[-1]["types"])
            raw_groups.pop()

    for idx, g in enumerate(raw_groups, start=1):
        g["index"] = idx
        g["types"] = sorted(set(g["types"]))
    return raw_groups


def _collect_reachable_upstream(target: Any, valid_paths: set[str]) -> set[str]:
    visited: set[str] = set()
    stack = [target]
    while stack:
        cur = stack.pop()
        if cur is None:
            continue
        p = cur.path()
        if p in visited or p not in valid_paths:
            continue
        visited.add(p)
        for inp in cur.inputs():
            if inp is not None:
                stack.append(inp)
    return visited


def trace_dependencies(node_path: str) -> dict[str, Any]:
    """Trace upstream and downstream node dependencies for a Houdini node."""
    import hou

    node = hou.node(node_path)
    if node is None:
        return {"ok": False, "error": f"Node not found: {node_path}"}

    upstream: list[str] = []
    seen_up: set[str] = set()
    q_up = deque(n for n in node.inputs() if n is not None)
    while q_up:
        cur = q_up.popleft()
        p = cur.path()
        if p in seen_up:
            continue
        seen_up.add(p)
        upstream.append(p)
        for inp in cur.inputs():
            if inp is not None:
                q_up.append(inp)

    downstream: list[str] = []
    seen_dn: set[str] = set()
    q_dn = deque(node.outputs())
    while q_dn:
        cur = q_dn.popleft()
        p = cur.path()
        if p in seen_dn:
            continue
        seen_dn.add(p)
        downstream.append(p)
        for out_n in cur.outputs():
            q_dn.append(out_n)

    return {
        "ok": True,
        "node": node.path(),
        "upstream": upstream,
        "downstream": downstream,
    }


def color_code_network_boxes(network_path: str) -> dict[str, Any]:
    """Assign deterministic semantic colors to NetworkBoxes for visual readability."""
    import hou

    net = hou.node(network_path)
    if net is None:
        return {"ok": False, "error": f"Network not found: {network_path}", "updated": 0}

    updated = 0
    for box in net.networkBoxes():
        label = f"{box.name()} {box.comment()}".lower()
        role = "default"
        if any(k in label for k in ("vex", "vel", "wrangle", "attrib")):
            role = "vex"
        elif any(k in label for k in ("sim", "vellum", "pyro", "rbd", "dop")):
            role = "sim"
        elif any(k in label for k in ("mat", "mtlx", "shade", "lookdev")):
            role = "material"
        elif any(k in label for k in ("out", "render", "export", "final")):
            role = "output"
        r, g, b = BOX_ROLE_COLORS[role]
        box.setColor(hou.Color((r, g, b)))
        updated += 1

    return {"ok": True, "network": net.path(), "updated": updated}


def inspect_network(network_path: str) -> dict[str, Any]:
    """Inspect a Houdini network (SOP/LOP/OBJ) with NetworkBoxes, Stage Map, attribute flow & diagnostics."""
    import hou

    net = hou.node(network_path)
    if net is None:
        return {"ok": False, "error": f"Network not found: {network_path}"}

    children = list(net.children())
    valid_paths = {n.path() for n in children}

    # 1. NetworkBoxes
    network_boxes: list[dict[str, Any]] = []
    box_by_node: dict[str, str] = {}
    for box in net.networkBoxes():
        bnodes = [n.name() for n in box.nodes()]
        label = box.comment().strip() or box.name()
        for n in box.nodes():
            box_by_node[n.path()] = label
        network_boxes.append(
            {
                "name": box.name(),
                "comment": box.comment(),
                "nodes": bnodes,
            }
        )

    # 2. Identify active display/render target
    display_node = None
    for n in children:
        with contextlib.suppress(Exception):
            if hasattr(n, "isDisplayFlagSet") and n.isDisplayFlagSet():
                display_node = n
                break
    if display_node is None and children:
        display_node = children[-1]

    reachable = _collect_reachable_upstream(display_node, valid_paths) if display_node else set()
    dead_nodes = sorted(n.name() for n in children if n.path() not in reachable)

    # 3. Topological walk + non-default parms + cook profile + attribute flow
    ordered = _topological_order(children)
    nodes_out: list[dict[str, Any]] = []
    cook_profile: list[dict[str, Any]] = []
    attr_flow: dict[str, dict[str, list[str]]] = {}

    for n in ordered:
        t0 = time.perf_counter()
        cook_err = ""
        try:
            n.cook(force=True)
            errs = n.errors()
            if errs:
                cook_err = "; ".join(errs)
        except Exception as exc:  # noqa: BLE001
            cook_err = str(exc)
        cook_ms = round((time.perf_counter() - t0) * 1000.0, 3)

        nd_parms = _non_default_parms(n)
        snippet = ""
        if n.parm("snippet") is not None:
            snippet = str(n.parm("snippet").eval() or "")
            writes, reads = _extract_vex_reads_writes(snippet)
            for aname in sorted(writes):
                slot = attr_flow.setdefault(aname, {"written_by": [], "read_by": []})
                if n.name() not in slot["written_by"]:
                    slot["written_by"].append(n.name())
            for aname in sorted(reads):
                slot = attr_flow.setdefault(aname, {"written_by": [], "read_by": []})
                if n.name() not in slot["read_by"]:
                    slot["read_by"].append(n.name())

        nodes_out.append(
            {
                "name": n.name(),
                "path": n.path(),
                "type": n.type().name(),
                "network_box": box_by_node.get(n.path(), ""),
                "inputs": [inp.name() for inp in n.inputs() if inp is not None],
                "non_default_parms": nd_parms,
                "errors": list(n.errors()),
                "warnings": list(n.warnings()),
                "is_dead": n.name() in dead_nodes,
            }
        )
        cook_profile.append({"node": n.name(), "type": n.type().name(), "cook_ms": cook_ms, "error": cook_err})

    cook_profile.sort(key=lambda item: item["cook_ms"], reverse=True)

    # 4. Geometry audit on display node (SOP networks)
    geo_audit: dict[str, Any] = {
        "node": display_node.path() if display_node else "",
        "points": 0,
        "prims": 0,
        "vertices": 0,
        "has_normals": False,
        "has_uv": False,
        "point_attribs": [],
        "prim_attribs": [],
        "vertex_attribs": [],
        "detail_attribs": [],
    }
    if display_node is not None and hasattr(display_node, "geometry"):
        with contextlib.suppress(Exception):
            g = display_node.geometry()
            if g is not None:
                pt_a = sorted(a.name() for a in g.pointAttribs())
                pr_a = sorted(a.name() for a in g.primAttribs())
                vt_a = sorted(a.name() for a in g.vertexAttribs())
                dt_a = sorted(a.name() for a in g.globalAttribs())
                geo_audit.update(
                    {
                        "points": len(g.points()),
                        "prims": len(g.prims()),
                        "vertices": sum(len(pr.vertices()) for pr in g.prims()),
                        "has_normals": ("N" in pt_a or "N" in vt_a),
                        "has_uv": ("uv" in pt_a or "uv" in vt_a),
                        "point_attribs": pt_a,
                        "prim_attribs": pr_a,
                        "vertex_attribs": vt_a,
                        "detail_attribs": dt_a,
                    }
                )

    active_ordered = [n for n in ordered if n.name() not in dead_nodes]
    stage_map = _build_stage_map(active_ordered or ordered, box_by_node, max_stages=8)

    return {
        "ok": True,
        "network": net.path(),
        "display_node": display_node.path() if display_node else "",
        "node_count": len(nodes_out),
        "network_boxes": network_boxes,
        "stage_map": stage_map,
        "attribute_flow": attr_flow,
        "nodes": nodes_out,
        "diagnostics": {
            "dead_nodes": dead_nodes,
            "cook_profile": cook_profile,
            "geometry_audit": geo_audit,
        },
    }


def generate_auto_docs(report: dict[str, Any]) -> str:
    """Render a clean Markdown Auto-Docs summary from an `inspect_network()` report."""
    lines: list[str] = [
        f"# Network Auto-Docs — `{report.get('network', '')}`",
        "",
        f"- **Display Node**: `{report.get('display_node', '')}`",
        f"- **Total Nodes**: `{report.get('node_count', 0)}`",
        "",
        "## Pipeline Stage Map",
        "",
    ]
    for st in report.get("stage_map") or []:
        nodes_str = ", ".join(f"`{n}`" for n in st.get("nodes") or [])
        lines.append(f"{st.get('index', 0)}. **{st.get('title', '')}** — {nodes_str}")

    boxes = report.get("network_boxes") or []
    if boxes:
        lines.extend(["", "## NetworkBoxes", ""])
        for b in boxes:
            lines.append(f"- **{b.get('comment') or b.get('name')}**: {', '.join(b.get('nodes') or [])}")

    aflow = report.get("attribute_flow") or {}
    if aflow:
        lines.extend(["", "## Attribute Flow", ""])
        for aname, info in sorted(aflow.items()):
            w = ", ".join(info.get("written_by") or []) or "—"
            r = ", ".join(info.get("read_by") or []) or "—"
            lines.append(f"- `@{aname}` — written by: {w} · read by: {r}")

    diag = report.get("diagnostics") or {}
    dead = diag.get("dead_nodes") or []
    ga = diag.get("geometry_audit") or {}
    lines.extend(
        [
            "",
            "## Diagnostics",
            "",
            f"- **Geometry**: `{ga.get('points', 0)}` pts · `{ga.get('prims', 0)}` prims · Normals: `{ga.get('has_normals', False)}` · UVs: `{ga.get('has_uv', False)}`",
            f"- **Dead / Unconnected Nodes**: {', '.join(f'`{d}`' for d in dead) if dead else 'None'}",
        ]
    )
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Houdini 22 Read-Only Graph Inspector & Diagnostics")
    parser.add_argument("--hip", default="", help="Optional .hip file to load first")
    parser.add_argument("--network", required=True, help="Network path e.g. /obj/geo1")
    parser.add_argument("--docs", action="store_true", help="Print Markdown Auto-Docs instead of JSON")
    args = parser.parse_args(argv)

    if args.hip:
        import hou

        hou.hipFile.load(args.hip, suppress_save_prompt=True, ignore_load_warnings=True)

    rep = inspect_network(args.network)
    if args.docs and rep.get("ok"):
        print(generate_auto_docs(rep))
    else:
        print(json.dumps(rep, indent=2))
    return 0 if rep.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
