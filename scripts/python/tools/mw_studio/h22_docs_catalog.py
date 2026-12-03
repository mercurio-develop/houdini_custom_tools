"""Complete Houdini 22.0.429 live node (4,569 nodes incl. 427 SideFX Labs) & official help FTS5 catalog.

Harvests live `hou.nodeType()` parameter schemas across SOP/LOP/DOP/COP/VOP/OBJ/ROP/TOP,
merges official SideFX documentation from `/opt/hfs22.0/houdini/help/*.zip`, attaches curated
Houdini 22 Gotcha Cards, and indexes everything into one fast SQLite FTS5 database
(`<library_root>/_index/h22_catalog.sqlite`) queryable in pure Python without launching `hython`.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import sqlite3
import time
import zipfile
from pathlib import Path
from typing import Any

DEFAULT_CATALOG_DB = Path(
    os.environ.get(
        "H22_CATALOG_DB",
        Path(os.environ.get("USD_LIBRARY_ROOT", "/run/media/tushita/DATA1/usd_library")) / "_index" / "h22_catalog.sqlite",
    )
)
DEFAULT_HELP_DIR = Path(os.environ.get("H22_HELP_DIR", "/opt/hfs22.0/houdini/help"))

HELP_ZIPS_TO_INDEX: tuple[tuple[str, str], ...] = (
    ("vex.zip", "vex"),
    ("hom.zip", "hom"),
    ("solaris.zip", "solaris"),
    ("vellum.zip", "vellum"),
    ("pyro.zip", "pyro"),
    ("tops.zip", "tops"),
    ("shade.zip", "shade"),
    ("render.zip", "render"),
    ("nodes.zip", "node_help"),
)

H22_GOTCHAS: tuple[dict[str, Any], ...] = (
    {
        "id": "h22_vellum_constraints",
        "title": "H22 Vellum Cloth uses vellumconstraints (not vellumcloth)",
        "keywords": ["vellum", "vellumconstraints", "vellumsolver", "vellumcloth", "cloth"],
        "body": "Houdini 22.0.429 does NOT have a `vellumcloth` SOP. Always create `vellumconstraints` with `constrainttype='cloth'` wired into `vellumsolver`.",
    },
    {
        "id": "h22_convex_hull",
        "title": "H22 Convex Hull / SimProxy uses shrinkwrap::2.0 (not convexhull)",
        "keywords": ["convexhull", "shrinkwrap", "shrinkwrap::2.0", "convexdecomposition", "simproxy", "collision"],
        "body": "Houdini 22.0.429 does NOT have a `convexhull` SOP. Use `shrinkwrap::2.0` (or `convexdecomposition`) for clean collision/simproxy convex hulls.",
    },
    {
        "id": "h22_solaris_variants",
        "title": "H22 Solaris Variants use addvariant (not variantblock)",
        "keywords": ["variant", "variantblock", "addvariant", "componentgeometry", "componentoutput", "solaris", "lop"],
        "body": "Houdini 22.0.429 LOPs do NOT have `variantblock`. Use `addvariant`, `componentgeometry`, `componentmaterial`, `componentoutput`, and `graftstages`.",
    },
    {
        "id": "h22_mtlx_dielectric",
        "title": "H22 MaterialX Dielectric Defaults & ColorSpace",
        "keywords": ["mtlx", "materialx", "standard_surface", "open_pbr", "metalness", "colorspace", "materiallibrary"],
        "body": "Set `metalness=0.0` (never 0.05) on unmapped dielectric shaders, `base=1.0`, `specular=1.0`, `IOR=1.5`, and set explicit OpenUSD `colorSpace='srgb_texture'` on color maps and `'raw'` on roughness/metallic/normal/ao.",
    },
    {
        "id": "h22_mtlx_normal_uv",
        "title": "H22 MaterialX Normal Chain & Explicit UV Primvar",
        "keywords": ["normal", "normalmap", "nd_normalmap", "uv", "geompropvalue", "mtlx"],
        "body": "Use `ND_image_vector3` (raw) -> `ND_normalmap_float` (never `ND_normalmap` or `ND_normalmap_vector3`) and wire `ND_geompropvalue_vector2` (`geomprop='st'`) into every `ND_image_*.inputs:texcoord`.",
    },
    {
        "id": "h22_hda_subnet",
        "title": "H22 HDA Creation via Subnet Instance createDigitalAsset",
        "keywords": ["hda", "digitalasset", "createdigitalasset", "subnet", "parmtemplategroup"],
        "body": "`createDigitalAsset()` lives on `hou.OpNode` subnet instances (`sub.createDigitalAsset(...)`), not base `hou.Node`. Promote parms via `defn.setParmTemplateGroup(ptg)` -> `defn.updateFromNode(hda)` -> `defn.save(path)`.",
    },
    {
        "id": "h22_karma_xpu",
        "title": "H22 Rendering uses Karma XPU + domelight::3.0 (not Mantra)",
        "keywords": ["karma", "karmarendersettings", "usdrender_rop", "domelight", "domelight::3.0", "mantra", "husk"],
        "body": "Always target `BRAY_HdKarmaXPU` via `karmarendersettings`, `usdrender_rop`, and `domelight::3.0` (never deprecated Mantra).",
    },
    {
        "id": "h22_sidefx_labs",
        "title": "H22 SideFX Labs Versioned Node Names (427 Installed)",
        "keywords": ["labs", "labs::", "autouv", "auto_uv", "maps_baker", "building_generator", "tree_generator", "biome"],
        "body": "SideFX Labs nodes use explicit `labs::` namespaces (e.g. `labs::autouv`, `labs::maps_baker::5.0`, `labs::building_generator`). Always look up the exact `node_type` and internal parm names via `get_node_spec` before calling `createNode()`.",
    },
    {
        "id": "h22_versioned_sops",
        "title": "H22 Versioned Core SOPs (scatter::2.0, copytopoints::2.0, polyreduce::2.0)",
        "keywords": ["scatter", "copytopoints", "polyreduce", "remesh", "matchsize"],
        "body": "Prefer Houdini 22 versioned SOPs (`scatter::2.0`, `copytopoints::2.0`, `polyreduce::2.0`, `remesh::2.0`, `filecache::2.0`) for predictable parameter schemas and multi-threaded performance.",
    },
    {
        "id": "h22_geomsubsets",
        "title": "H22 Multi-Material UsdGeom.Subsets Partition Family",
        "keywords": ["geomsubset", "multimaterial", "materialbind", "subset", "usd", "solaris"],
        "body": "Bind multi-material meshes using `UsdGeom.Subset` with `familyName='materialBind'` and `UsdGeom.Subset.SetFamilyType(mesh, UsdShade.Tokens.materialBind, UsdGeom.Tokens.partition)`.",
    },
)

TITLE_RE = re.compile(r"^=\s*(.+?)\s*=\s*$", re.MULTILINE)
SUMMARY_RE = re.compile(r'"""(.*?)"""', re.DOTALL)
HEADER_KV_RE = re.compile(r"^#([a-zA-Z0-9_]+):\s*(.+?)\s*$", re.MULTILINE)


def _clean_wiki_text(raw: str, max_chars: int = 1600) -> tuple[str, str, dict[str, str], str]:
    headers = {k.lower(): v.strip() for k, v in HEADER_KV_RE.findall(raw[:1200])}
    m_title = TITLE_RE.search(raw[:1600])
    title = m_title.group(1).strip() if m_title else ""
    m_sum = SUMMARY_RE.search(raw[:2200])
    summary = re.sub(r"\s+", " ", m_sum.group(1)).strip() if m_sum else ""

    # Strip header pragma lines for readable body excerpt
    body_lines = [ln for ln in raw.splitlines() if not ln.startswith("#")]
    body = re.sub(r"\n{3,}", "\n\n", "\n".join(body_lines)).strip()
    if len(body) > max_chars:
        body = body[:max_chars] + "..."
    return title, summary, headers, body


def _load_nodes_help_map(help_dir: Path) -> dict[tuple[str, str], tuple[str, str]]:
    """Load `(context_upper, internal_lower) -> (summary, excerpt)` from `nodes.zip`."""
    out: dict[tuple[str, str], tuple[str, str]] = {}
    nz = help_dir / "nodes.zip"
    if not nz.is_file():
        return out
    ctx_map = {
        "sop": "SOP",
        "lop": "LOP",
        "dop": "DOP",
        "cop": "COP",
        "cop2": "COP",
        "vop": "VOP",
        "obj": "OBJ",
        "out": "ROP",
        "rop": "ROP",
        "top": "TOP",
    }
    with zipfile.ZipFile(nz, "r") as zf:
        for name in zf.namelist():
            if not name.endswith(".txt") or "/" not in name:
                continue
            folder, fname = name.split("/", 1)
            cat = ctx_map.get(folder.lower())
            if not cat:
                continue
            raw = zf.read(name).decode("utf-8", errors="replace")
            _title, summary, headers, body = _clean_wiki_text(raw, max_chars=900)
            internal = (headers.get("internal") or Path(fname).stem).strip().lower()
            out[(cat, internal)] = (summary, body)
            # Also index without version suffix (e.g. `scatter--2.0` -> `scatter`)
            base = internal.split("--", 1)[0].split("::", 1)[0]
            out.setdefault((cat, base), (summary, body))
    return out


def _extract_parms_compact(node_type: Any, max_parms: int = 48) -> tuple[int, dict[str, dict[str, Any]]]:
    parms: dict[str, dict[str, Any]] = {}
    total = 0

    def _walk(templates: Any) -> None:
        nonlocal total
        for t in templates:
            if hasattr(t, "parmTemplates"):
                _walk(t.parmTemplates())
                continue
            name = t.name() if hasattr(t, "name") else ""
            if not name or name in parms:
                continue
            ptype = str(t.type()).split(".")[-1] if hasattr(t, "type") else "Unknown"
            if ptype in ("Folder", "FolderSet", "Separator", "Label"):
                continue
            total += 1
            if len(parms) >= max_parms:
                continue
            info: dict[str, Any] = {
                "label": t.label() if hasattr(t, "label") else name,
                "type": ptype,
            }
            if hasattr(t, "defaultValue"):
                with contextlib.suppress(Exception):
                    dv = t.defaultValue()
                    info["default"] = list(dv) if isinstance(dv, tuple) else dv
            if hasattr(t, "menuItems"):
                with contextlib.suppress(Exception):
                    mi = list(t.menuItems())
                    if mi:
                        info["menu_items"] = mi[:12]
            parms[name] = info

    with contextlib.suppress(Exception):
        _walk(node_type.parmTemplateGroup().entries())
    return total, parms


def _extract_hda_help(node_type: Any) -> str:
    with contextlib.suppress(Exception):
        defn = node_type.definition()
        if defn is not None:
            secs = defn.sections()
            if "Help" in secs:
                raw = secs["Help"].contents()
                if isinstance(raw, bytes):
                    raw = raw.decode("utf-8", errors="replace")
                return str(raw or "")
    return ""


def _init_schema(con: sqlite3.Connection) -> None:
    con.executescript(
        """
        PRAGMA journal_mode=WAL;
        DROP TABLE IF EXISTS nodes;
        DROP TABLE IF EXISTS help_docs;
        DROP TABLE IF EXISTS gotchas;
        DROP TABLE IF EXISTS meta;
        DROP TABLE IF EXISTS catalog_fts;

        CREATE TABLE meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );

        CREATE TABLE nodes (
            id TEXT PRIMARY KEY,
            category TEXT NOT NULL,
            node_type TEXT NOT NULL,
            label TEXT NOT NULL,
            is_labs INTEGER NOT NULL DEFAULT 0,
            min_inputs INTEGER NOT NULL DEFAULT 0,
            max_inputs INTEGER NOT NULL DEFAULT 0,
            parm_count INTEGER NOT NULL DEFAULT 0,
            summary TEXT NOT NULL DEFAULT '',
            help_excerpt TEXT NOT NULL DEFAULT '',
            parms_json TEXT NOT NULL DEFAULT '{}'
        );

        CREATE INDEX idx_nodes_cat ON nodes(category);
        CREATE INDEX idx_nodes_labs ON nodes(is_labs);
        CREATE INDEX idx_nodes_type ON nodes(node_type);

        CREATE TABLE help_docs (
            id TEXT PRIMARY KEY,
            topic TEXT NOT NULL,
            title TEXT NOT NULL,
            summary TEXT NOT NULL DEFAULT '',
            body TEXT NOT NULL DEFAULT '',
            source_zip TEXT NOT NULL DEFAULT ''
        );

        CREATE TABLE gotchas (
            id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            keywords_json TEXT NOT NULL,
            body TEXT NOT NULL
        );

        CREATE VIRTUAL TABLE catalog_fts USING fts5(
            entry_id UNINDEXED,
            kind UNINDEXED,
            category UNINDEXED,
            is_labs UNINDEXED,
            title,
            keywords,
            body,
            tokenize='unicode61'
        );
        """
    )


def build_h22_catalog(
    db_path: str | Path = DEFAULT_CATALOG_DB,
    *,
    help_dir: str | Path = DEFAULT_HELP_DIR,
) -> dict[str, Any]:
    """Harvest live Houdini 22.0.429 nodes + official help zips + H22 Gotchas into SQLite FTS5."""
    import hou

    t0 = time.perf_counter()
    dst = Path(db_path).resolve()
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp_db = dst.with_suffix(f".sqlite.{os.getpid()}.tmp")
    if tmp_db.exists():
        tmp_db.unlink()

    hdir = Path(help_dir)
    node_help_map = _load_nodes_help_map(hdir)

    con = sqlite3.connect(str(tmp_db))
    try:
        _init_schema(con)

        # 1. Harvest live Houdini 22.0.429 nodes across all 8 contexts
        categories = (
            ("SOP", hou.sopNodeTypeCategory()),
            ("LOP", hou.lopNodeTypeCategory()),
            ("DOP", hou.dopNodeTypeCategory()),
            ("COP", hou.copNodeTypeCategory()),
            ("VOP", hou.vopNodeTypeCategory()),
            ("OBJ", hou.objNodeTypeCategory()),
            ("ROP", hou.ropNodeTypeCategory()),
            ("TOP", hou.topNodeTypeCategory()),
        )

        node_rows: list[tuple[Any, ...]] = []
        fts_rows: list[tuple[Any, ...]] = []
        cat_counts: dict[str, int] = {}
        labs_count = 0

        for cat_name, cat_obj in categories:
            nt_map = cat_obj.nodeTypes()
            cat_counts[cat_name] = len(nt_map)
            for ntype_name, ntype in sorted(nt_map.items()):
                is_labs = 1 if ntype_name.startswith("labs::") else 0
                if is_labs:
                    labs_count += 1
                label = str(ntype.description() or ntype_name)
                min_in = 0
                max_in = 0
                with contextlib.suppress(Exception):
                    min_in = int(ntype.minNumInputs())
                    max_in = int(ntype.maxNumInputs())

                parm_count, parms_dict = _extract_parms_compact(ntype)
                summary = ""
                excerpt = ""

                # Merge official nodes.zip help or embedded HDA Help section (for Labs!)
                base_low = ntype_name.lower()
                short_base = base_low.split("::", 1)[0]
                if (cat_name, base_low.replace("::", "--")) in node_help_map:
                    summary, excerpt = node_help_map[(cat_name, base_low.replace("::", "--"))]
                elif (cat_name, short_base) in node_help_map:
                    summary, excerpt = node_help_map[(cat_name, short_base)]
                if not summary:
                    hda_raw = _extract_hda_help(ntype)
                    if hda_raw:
                        _t, s_hda, _hdr, b_hda = _clean_wiki_text(hda_raw, max_chars=900)
                        summary = s_hda
                        excerpt = b_hda
                if not summary:
                    summary = f"{label} ({cat_name} {'SideFX Labs ' if is_labs else ''}node, {parm_count} parms)"

                entry_id = f"{cat_name}:{ntype_name}"
                parm_names_str = " ".join(parms_dict.keys())
                node_rows.append(
                    (
                        entry_id,
                        cat_name,
                        ntype_name,
                        label,
                        is_labs,
                        min_in,
                        max_in,
                        parm_count,
                        summary,
                        excerpt,
                        json.dumps(parms_dict, separators=(",", ":")),
                    )
                )
                fts_rows.append(
                    (
                        entry_id,
                        "node",
                        cat_name,
                        str(is_labs),
                        f"{ntype_name} {label}",
                        f"{cat_name} {'labs sidefx' if is_labs else ''} {ntype_name.replace('::', ' ')} {parm_names_str}",
                        f"{summary} {excerpt[:400]}",
                    )
                )

        con.executemany(
            """
            INSERT INTO nodes (id, category, node_type, label, is_labs, min_inputs, max_inputs, parm_count, summary, help_excerpt, parms_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            node_rows,
        )

        # 2. Harvest official Houdini 22 help articles (VEX, HOM, Solaris, Vellum, Pyro, TOPs, etc.)
        doc_rows: list[tuple[Any, ...]] = []
        seen_doc_ids: set[str] = set()
        for zip_name, topic in HELP_ZIPS_TO_INDEX:
            zp = hdir / zip_name
            if not zp.is_file():
                continue
            with zipfile.ZipFile(zp, "r") as zf:
                for member in zf.namelist():
                    if not member.endswith(".txt"):
                        continue
                    # Skip huge apex duplicates inside nodes.zip (already indexed as live nodes)
                    if zip_name == "nodes.zip" and not member.startswith(("sop/", "lop/", "dop/", "cop/", "vop/", "top/")):
                        continue
                    doc_id = f"doc:{topic}:{member[:-4]}"
                    if doc_id in seen_doc_ids:
                        continue
                    seen_doc_ids.add(doc_id)
                    raw = zf.read(member).decode("utf-8", errors="replace")
                    title, summary, headers, body = _clean_wiki_text(raw, max_chars=1400)
                    title = title or Path(member).stem
                    tags = headers.get("tags", "")
                    doc_rows.append((doc_id, topic, title, summary, body, zip_name))
                    fts_rows.append(
                        (
                            doc_id,
                            "doc",
                            topic.upper(),
                            "0",
                            title,
                            f"{topic} {Path(member).stem} {tags}",
                            f"{summary} {body[:600]}",
                        )
                    )

        con.executemany(
            "INSERT INTO help_docs (id, topic, title, summary, body, source_zip) VALUES (?, ?, ?, ?, ?, ?)",
            doc_rows,
        )

        # 3. Insert curated Houdini 22 Gotcha Cards
        gotcha_rows: list[tuple[Any, ...]] = []
        for g in H22_GOTCHAS:
            kw_str = " ".join(g["keywords"])
            gotcha_rows.append((g["id"], g["title"], json.dumps(g["keywords"]), g["body"]))
            fts_rows.append((g["id"], "gotcha", "H22", "0", g["title"], kw_str, g["body"]))
        con.executemany("INSERT INTO gotchas (id, title, keywords_json, body) VALUES (?, ?, ?, ?)", gotcha_rows)

        con.executemany(
            "INSERT INTO catalog_fts (entry_id, kind, category, is_labs, title, keywords, body) VALUES (?, ?, ?, ?, ?, ?, ?)",
            fts_rows,
        )

        hver = hou.applicationVersionString()
        meta_rows = [
            ("houdini_version", hver),
            ("node_count", str(len(node_rows))),
            ("labs_count", str(labs_count)),
            ("help_doc_count", str(len(doc_rows))),
            ("gotcha_count", str(len(gotcha_rows))),
            ("category_counts_json", json.dumps(cat_counts)),
            ("built_at_epoch", str(int(time.time()))),
        ]
        con.executemany("INSERT INTO meta (key, value) VALUES (?, ?)", meta_rows)
        con.commit()
    finally:
        con.close()

    tmp_db.replace(dst)
    elapsed_s = round(time.perf_counter() - t0, 2)
    return {
        "ok": True,
        "db_path": str(dst),
        "houdini_version": hver,
        "node_count": len(node_rows),
        "labs_count": labs_count,
        "help_doc_count": len(doc_rows),
        "gotcha_count": len(gotcha_rows),
        "category_counts": cat_counts,
        "elapsed_s": elapsed_s,
    }


def _matching_gotchas(con: sqlite3.Connection, query_terms: list[str]) -> list[dict[str, str]]:
    low_terms = [t.lower() for t in query_terms if t]
    out: list[dict[str, str]] = []
    for row in con.execute("SELECT id, title, keywords_json, body FROM gotchas").fetchall():
        kws = [str(k).lower() for k in json.loads(row[2])]
        if any(any(kw in t or t in kw for kw in kws) for t in low_terms):
            out.append({"id": row[0], "title": row[1], "body": row[3]})
    return out


def _fts_query(raw: str) -> str:
    tokens = [t for t in re.findall(r"[A-Za-z0-9_]+", str(raw or "")) if len(t) >= 2]
    if not tokens:
        return ""
    return " AND ".join(f"{t}*" for t in tokens[:8])


def search_catalog(
    db_path: str | Path = DEFAULT_CATALOG_DB,
    query: str = "",
    *,
    category: str = "",
    labs_only: bool = False,
    kind: str = "all",
    limit: int = 12,
) -> list[dict[str, Any]]:
    """Fast pure-Python SQLite FTS5 search over all 4,569 H22 nodes, 427 Labs, and official help docs."""
    p = Path(db_path).resolve()
    if not p.is_file():
        return []
    con = sqlite3.connect(str(p))
    con.row_factory = sqlite3.Row
    try:
        fts_q = _fts_query(query)
        max_n = max(1, min(60, int(limit)))

        if not fts_q:
            # Return top nodes (optionally Labs-filtered) when query is blank
            sql = "SELECT id, category, node_type, label, is_labs, parm_count, summary FROM nodes WHERE 1=1"
            params: list[Any] = []
            if labs_only:
                sql += " AND is_labs = 1"
            if category:
                sql += " AND upper(category) = upper(?)"
                params.append(category)
            sql += " ORDER BY is_labs DESC, node_type ASC LIMIT ?"
            params.append(max_n)
            rows = con.execute(sql, params).fetchall()
            return [
                {
                    "id": r["id"],
                    "kind": "node",
                    "category": r["category"],
                    "node_type": r["node_type"],
                    "label": r["label"],
                    "is_labs": bool(r["is_labs"]),
                    "parm_count": r["parm_count"],
                    "summary": r["summary"],
                }
                for r in rows
            ]

        clauses = ["catalog_fts MATCH ?"]
        params = [fts_q]
        if kind in ("node", "doc", "gotcha"):
            clauses.append("kind = ?")
            params.append(kind)
        if labs_only:
            clauses.append("is_labs = '1'")
        if category:
            clauses.append("upper(category) = upper(?)")
            params.append(category)

        sql = f"SELECT entry_id, kind, category, is_labs, title FROM catalog_fts WHERE {' AND '.join(clauses)} ORDER BY bm25(catalog_fts) LIMIT ?"
        params.append(max_n)
        hits = con.execute(sql, params).fetchall()

        results: list[dict[str, Any]] = []
        for h in hits:
            eid = h["entry_id"]
            k = h["kind"]
            if k == "node":
                nr = con.execute(
                    "SELECT id, category, node_type, label, is_labs, parm_count, summary FROM nodes WHERE id = ?",
                    (eid,),
                ).fetchone()
                if nr:
                    results.append(
                        {
                            "id": nr["id"],
                            "kind": "node",
                            "category": nr["category"],
                            "node_type": nr["node_type"],
                            "label": nr["label"],
                            "is_labs": bool(nr["is_labs"]),
                            "parm_count": nr["parm_count"],
                            "summary": nr["summary"],
                        }
                    )
            elif k == "doc":
                dr = con.execute(
                    "SELECT id, topic, title, summary, source_zip FROM help_docs WHERE id = ?",
                    (eid,),
                ).fetchone()
                if dr:
                    results.append(
                        {
                            "id": dr["id"],
                            "kind": "doc",
                            "category": dr["topic"].upper(),
                            "node_type": dr["title"],
                            "label": dr["title"],
                            "is_labs": False,
                            "summary": dr["summary"],
                            "source_zip": dr["source_zip"],
                        }
                    )
            else:
                gr = con.execute("SELECT id, title, body FROM gotchas WHERE id = ?", (eid,)).fetchone()
                if gr:
                    results.append(
                        {
                            "id": gr["id"],
                            "kind": "gotcha",
                            "category": "H22",
                            "node_type": gr["id"],
                            "label": gr["title"],
                            "is_labs": False,
                            "summary": gr["body"],
                        }
                    )
        return results
    finally:
        con.close()


def get_node_spec(
    db_path: str | Path,
    category: str,
    node_type: str,
) -> dict[str, Any]:
    """Fetch exact internal parms, official help excerpt, and H22 Gotcha Cards for one node."""
    p = Path(db_path).resolve()
    if not p.is_file():
        return {"ok": False, "error": f"Catalog DB not found: {p}"}
    con = sqlite3.connect(str(p))
    con.row_factory = sqlite3.Row
    try:
        cat = str(category or "").strip().upper()
        nt = str(node_type or "").strip()
        row = None
        if cat:
            row = con.execute(
                "SELECT * FROM nodes WHERE upper(category) = ? AND lower(node_type) = lower(?)",
                (cat, nt),
            ).fetchone()
        if row is None:
            row = con.execute(
                "SELECT * FROM nodes WHERE lower(node_type) = lower(?) OR lower(id) = lower(?) LIMIT 1",
                (nt, nt),
            ).fetchone()
        if row is None:
            gotchas = _matching_gotchas(con, [nt, cat])
            return {"ok": False, "error": f"Node not found: {cat}:{nt}", "gotchas": gotchas}

        gotchas = _matching_gotchas(con, [row["node_type"], row["label"], row["category"]])
        return {
            "ok": True,
            "id": row["id"],
            "category": row["category"],
            "node_type": row["node_type"],
            "label": row["label"],
            "is_labs": bool(row["is_labs"]),
            "min_inputs": row["min_inputs"],
            "max_inputs": row["max_inputs"],
            "parm_count": row["parm_count"],
            "summary": row["summary"],
            "help_excerpt": row["help_excerpt"],
            "parms": json.loads(row["parms_json"] or "{}"),
            "gotchas": gotchas,
        }
    finally:
        con.close()


def catalog_stats(db_path: str | Path = DEFAULT_CATALOG_DB) -> dict[str, Any]:
    p = Path(db_path).resolve()
    if not p.is_file():
        return {"ok": False, "exists": False, "db_path": str(p)}
    con = sqlite3.connect(str(p))
    try:
        meta = dict(con.execute("SELECT key, value FROM meta").fetchall())
        return {
            "ok": True,
            "exists": True,
            "db_path": str(p),
            "size_mb": round(p.stat().st_size / 1e6, 2),
            "houdini_version": meta.get("houdini_version", ""),
            "node_count": int(meta.get("node_count", 0)),
            "labs_count": int(meta.get("labs_count", 0)),
            "help_doc_count": int(meta.get("help_doc_count", 0)),
            "gotcha_count": int(meta.get("gotcha_count", 0)),
            "category_counts": json.loads(meta.get("category_counts_json", "{}")),
        }
    finally:
        con.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Houdini 22.0.429 Full Node, SideFX Labs & Help FTS5 Catalog")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_bld = sub.add_parser("build", help="Harvest live H22.0.429 nodes + help zips into SQLite FTS5 (run via hython)")
    p_bld.add_argument("--db", default=str(DEFAULT_CATALOG_DB))
    p_bld.add_argument("--help-dir", default=str(DEFAULT_HELP_DIR))

    p_st = sub.add_parser("stats", help="Show catalog statistics")
    p_st.add_argument("--db", default=str(DEFAULT_CATALOG_DB))

    p_q = sub.add_parser("search", help="Search H22 nodes, SideFX Labs, VEX/HOM docs & gotchas")
    p_q.add_argument("--db", default=str(DEFAULT_CATALOG_DB))
    p_q.add_argument("--query", default="")
    p_q.add_argument("--category", default="")
    p_q.add_argument("--labs-only", action="store_true", default=False)
    p_q.add_argument("--kind", choices=["all", "node", "doc", "gotcha"], default="all")
    p_q.add_argument("--limit", type=int, default=12)

    p_sp = sub.add_parser("spec", help="Get exact internal parms, help & gotchas for one node")
    p_sp.add_argument("--db", default=str(DEFAULT_CATALOG_DB))
    p_sp.add_argument("--category", default="")
    p_sp.add_argument("--node-type", required=True)

    args = parser.parse_args(argv)
    if args.cmd == "build":
        print(json.dumps(build_h22_catalog(args.db, help_dir=args.help_dir), indent=2))
        return 0
    if args.cmd == "stats":
        print(json.dumps(catalog_stats(args.db), indent=2))
        return 0
    if args.cmd == "search":
        print(
            json.dumps(
                {
                    "ok": True,
                    "results": search_catalog(
                        args.db,
                        args.query,
                        category=args.category,
                        labs_only=args.labs_only,
                        kind=args.kind,
                        limit=args.limit,
                    ),
                },
                indent=2,
            )
        )
        return 0
    if args.cmd == "spec":
        res = get_node_spec(args.db, args.category, args.node_type)
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
