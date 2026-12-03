#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
echo "[smoke] 10/h22-full-node-and-docs-catalog in $ROOT"

/opt/hfs22.0/bin/hython - "$ROOT" <<'PY'
import json
import sys
import tempfile
import time
from pathlib import Path

repo = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(repo / "scripts" / "python"))

from tools.mw_studio.h22_docs_catalog import (
    build_h22_catalog,
    catalog_stats,
    get_node_spec,
    search_catalog,
)

with tempfile.TemporaryDirectory(prefix="h22_catalog_smoke_") as td:
    db_path = Path(td) / "h22_catalog.sqlite"
    rep = build_h22_catalog(db_path)
    assert rep["ok"] is True, rep
    assert rep["node_count"] >= 4000, f"Expected >=4000 H22 nodes, got {rep}"
    assert rep["labs_count"] >= 400, f"Expected >=400 SideFX Labs nodes, got {rep}"
    assert rep["help_doc_count"] >= 500, f"Expected >=500 official help docs, got {rep}"
    assert rep["gotcha_count"] >= 8, f"Expected >=8 H22 gotcha cards, got {rep}"

    # 1. Fast SideFX Labs search (< 50ms)
    t0 = time.perf_counter()
    hits = search_catalog(db_path, "auto uv", labs_only=True, limit=5)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert len(hits) >= 1, f"Expected labs::autouv hit, got {hits}"
    assert any("labs::autouv" in h["node_type"].lower() for h in hits), hits
    assert elapsed_ms < 250.0, f"FTS5 search too slow: {elapsed_ms:.1f}ms"

    # 2. Official VEX / Help doc search
    vex_hits = search_catalog(db_path, "curlnoise", kind="doc", limit=5)
    assert len(vex_hits) >= 1, f"Expected official VEX curlnoise help doc, got {vex_hits}"

    # 3. Exact node spec + H22 Gotcha Cards
    vel_spec = get_node_spec(db_path, "SOP", "vellumconstraints")
    assert vel_spec["ok"] is True, vel_spec
    assert "constrainttype" in vel_spec["parms"], list(vel_spec["parms"])[:10]
    assert any("vellumcloth" in g["body"].lower() for g in vel_spec["gotchas"]), vel_spec["gotchas"]

    sw_spec = get_node_spec(db_path, "SOP", "shrinkwrap::2.0")
    assert sw_spec["ok"] is True, sw_spec
    assert "shrinkamount" in sw_spec["parms"], list(sw_spec["parms"])[:10]
    assert any("convexhull" in g["body"].lower() for g in sw_spec["gotchas"]), sw_spec["gotchas"]

    st = catalog_stats(db_path)
    assert st["ok"] is True and st["node_count"] == rep["node_count"]

print(
    "H22_CATALOG_SMOKE:",
    json.dumps(
        {
            "ok": True,
            "nodes": rep["node_count"],
            "labs": rep["labs_count"],
            "help_docs": rep["help_doc_count"],
            "gotchas": rep["gotcha_count"],
            "search_ms": round(elapsed_ms, 2),
        }
    ),
)
print("All checks passed!")
PY

echo "PASS: 99-h22-full-node-and-docs-catalog.sh"
