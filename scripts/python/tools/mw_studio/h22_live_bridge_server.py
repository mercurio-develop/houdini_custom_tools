"""In-Houdini side of the mw_studio live bridge (`127.0.0.1:9876`).

Run inside a Houdini 22 GUI session (Python Shell or the `MW Studio Bridge` shelf tool):

    from tools.mw_studio.h22_live_bridge_server import start_bridge
    start_bridge()

Every request is one JSON line; it is executed on Houdini's main thread through
`hdefereval` and answered with one JSON line. `tools.mw_studio.h22_live_bridge` is the client.
Commands: `ping`, `deliver_single_undo` (installs an HDA inside one undo group), `capture_viewport`.
"""

from __future__ import annotations

import json
import os
import socketserver
import threading
from typing import Any

BRIDGE_HOST = "127.0.0.1"
BRIDGE_PORT = int(os.environ.get("H22_BRIDGE_PORT", "9876"))

_SERVER: socketserver.TCPServer | None = None


def handle_bridge_command(req: dict[str, Any]) -> dict[str, Any]:
    """Execute one bridge command; must run on Houdini's main thread."""
    import hou

    cmd = req.get("command")
    if cmd == "ping":
        sel = [n.path() for n in hou.selectedNodes()]
        return {"ok": True, "houdini_version": hou.applicationVersionString(), "selection": sel}
    if cmd == "deliver_single_undo":
        payload = req.get("payload") or {}
        label = str(req.get("undo_label") or "MW Studio Deliver")
        with hou.undos.group(label):
            hda_file = str(payload.get("hda_file") or "")
            if hda_file:
                hou.hda.installFile(hda_file)
            return {"ok": True, "single_undo": True, "hda_installed": bool(hda_file)}
    if cmd == "capture_viewport":
        if not hou.isUIAvailable():
            return {"ok": False, "error": "No UI: capture_viewport needs a Houdini GUI session"}
        out_path = str(req.get("out_path") or "/tmp/mw_studio_viewport.png")
        pane = hou.ui.paneTabOfType(hou.paneTabType.SceneViewer)
        if pane is None:
            return {"ok": False, "error": "No active SceneViewer viewport"}
        pane.curViewport().saveFlipbook(out_path)
        return {"ok": True, "image_path": out_path}
    return {"ok": False, "error": f"Unknown command: {cmd}"}


class _Handler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        raw = self.rfile.readline()
        if not raw:
            return
        try:
            req = json.loads(raw.decode("utf-8"))
            import hdefereval

            resp = hdefereval.executeInMainThreadWithResult(handle_bridge_command, req)
        except Exception as exc:  # noqa: BLE001 - one bad request must not kill the bridge
            resp = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        self.wfile.write((json.dumps(resp) + "\n").encode("utf-8"))


class _Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


def start_bridge(port: int = BRIDGE_PORT) -> dict[str, Any]:
    """Start the bridge once per Houdini session; later calls report the running one."""
    global _SERVER
    if _SERVER is not None:
        return {"ok": True, "already_running": True, "port": _SERVER.server_address[1]}
    try:
        srv = _Server((BRIDGE_HOST, int(port)), _Handler)
    except OSError as exc:
        return {"ok": False, "port": int(port), "error": str(exc)}
    threading.Thread(target=srv.serve_forever, name="mw_studio_bridge", daemon=True).start()
    _SERVER = srv
    return {"ok": True, "already_running": False, "port": srv.server_address[1]}


def stop_bridge() -> dict[str, Any]:
    """Stop the bridge if this session started it."""
    global _SERVER
    if _SERVER is None:
        return {"ok": True, "was_running": False}
    _SERVER.shutdown()
    _SERVER.server_close()
    _SERVER = None
    return {"ok": True, "was_running": True}
