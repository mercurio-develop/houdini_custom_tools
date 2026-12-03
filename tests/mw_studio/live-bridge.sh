#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
echo "[smoke] 09/live-bridge-and-h22-panel in $ROOT"

python3 - "$ROOT" <<'PY'
import json
import socket
import socketserver
import sys
import tempfile
import threading
from pathlib import Path

repo = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(repo / "scripts" / "python"))

from tools.mw_studio.h22_live_bridge import (
    bridge_status,
    capture_viewport,
    deliver_verified_run,
    deliver_with_single_undo,
)

# 1. Mock local Houdini :9876 JSON-line TCP bridge
bridge_state = {
    "container_hash": "abc123initial",
    "undo_groups": [],
}

class MockH22Handler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        raw = self.rfile.readline()
        if not raw:
            return
        req = json.loads(raw.decode("utf-8"))
        cmd = req.get("command")
        if cmd == "ping":
            resp = {"ok": True, "houdini_version": "22.0.429", "selection": ["/obj/hero_geo/OUT"]}
        elif cmd == "deliver_single_undo":
            exp = req.get("expected_hash") or ""
            if exp and exp != bridge_state["container_hash"] and not req.get("force"):
                resp = {
                    "ok": False,
                    "reason": "hand_edit_drift",
                    "actual_hash": bridge_state["container_hash"],
                }
            else:
                bridge_state["undo_groups"].append(req.get("undo_label", "MW Studio Deliver"))
                bridge_state["container_hash"] = "def456updated"
                resp = {
                    "ok": True,
                    "single_undo": True,
                    "delivered_node": "/obj/mw_studio_delivered",
                    "new_hash": bridge_state["container_hash"],
                }
        elif cmd == "capture_viewport":
            resp = {"ok": True, "image_path": req.get("out_path") or "/tmp/mock_vp.png"}
        else:
            resp = {"ok": False, "error": f"unknown command: {cmd}"}
        self.wfile.write((json.dumps(resp) + "\n").encode("utf-8"))

class ReusableTCPServer(socketserver.TCPServer):
    allow_reuse_address = True

with ReusableTCPServer(("127.0.0.1", 0), MockH22Handler) as srv:
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        st = bridge_status(port=port)
        assert st["connected"] is True and st["houdini_version"] == "22.0.429", st
        assert st["selection"] == ["/obj/hero_geo/OUT"]

        # Drift guard refuses stale expected_hash
        drift = deliver_with_single_undo(
            {"hda_file": "/tmp/demo.hda"},
            expected_hash="stale_manual_edit_hash",
            port=port,
        )
        assert drift["ok"] is False and drift["reason"] == "hand_edit_drift", drift

        # Valid 1-Undo delivery succeeds
        ok_deliv = deliver_with_single_undo(
            {"hda_file": "/tmp/demo.hda"},
            expected_hash="abc123initial",
            port=port,
        )
        assert ok_deliv["ok"] is True and ok_deliv["single_undo"] is True, ok_deliv
        assert len(bridge_state["undo_groups"]) == 1

        vp = capture_viewport("/tmp/vp_snap.png", port=port)
        assert vp["ok"] is True and vp["image_path"] == "/tmp/vp_snap.png", vp
    finally:
        srv.shutdown()

# 2. Closed bridge port -> graceful headless fallback + layers/fx/*.usda export
s = socket.socket()
s.bind(("127.0.0.1", 0))
closed_port = s.getsockname()[1]
s.close()

off = bridge_status(port=closed_port)
assert off["connected"] is False, off

with tempfile.TemporaryDirectory(prefix="h22_bridge_headless_") as td:
    tmp = Path(td)
    src_usd = tmp / "preview.usda"
    src_usd.write_text('#usda 1.0\ndef Xform "FxLayer" {}\n', encoding="utf-8")
    asset_dir = tmp / "asset_target"
    asset_dir.mkdir()

    hl = deliver_verified_run(
        {"preview_usd": str(src_usd), "hda_file": ""},
        asset_dir=asset_dir,
        fx_layer_name="sop_hda",
        port=closed_port,
    )
    assert hl["ok"] is True and hl["mode"] == "headless_export", hl
    fx_usd = Path(hl["fx_layer_usd"])
    assert fx_usd.is_file() and fx_usd.parent.name == "fx" and fx_usd.parent.parent.name == "layers"

print("LIVE_BRIDGE_SMOKE:", json.dumps({"ok": True, "mock_undo": True, "headless_fallback": True}))
print("All checks passed!")
PY

echo "PASS: live-bridge"
