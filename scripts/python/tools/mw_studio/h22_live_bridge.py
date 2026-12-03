"""Localhost Houdini 22 live bridge client (:9876) & headless non-destructive USD fallback.

Talks to the in-Houdini server (`tools.mw_studio.h22_live_bridge_server.start_bridge`) over localhost TCP
(`127.0.0.1:9876`, main-thread `hdefereval.executeInMainThreadWithResult` dispatch) for:
- Single-Undo verified container / HDA delivery with manual hand-edit hash guard
- Live node selection attach & viewport capture
- Graceful headless degradation (`layers/fx/<name>.usda` + `.hda`/`.hip` export) when GUI is closed
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import socket
from pathlib import Path
from typing import Any

DEFAULT_BRIDGE_HOST = os.environ.get("H22_BRIDGE_HOST", "127.0.0.1")
DEFAULT_BRIDGE_PORT = int(os.environ.get("H22_BRIDGE_PORT", "9876"))


def _send_bridge_rpc(
    payload: dict[str, Any],
    *,
    host: str = DEFAULT_BRIDGE_HOST,
    port: int = DEFAULT_BRIDGE_PORT,
    timeout: float = 3.0,
) -> dict[str, Any]:
    raw = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
    with socket.create_connection((host, int(port)), timeout=timeout) as sock:
        sock.settimeout(timeout)
        sock.sendall(raw)
        chunks: list[bytes] = []
        while True:
            buf = sock.recv(65536)
            if not buf:
                break
            chunks.append(buf)
            if b"\n" in buf:
                break
    text = b"".join(chunks).decode("utf-8", errors="replace").strip()
    if not text:
        return {"ok": False, "error": "Empty response from Houdini bridge"}
    return json.loads(text.splitlines()[0])


def bridge_status(
    *,
    host: str = DEFAULT_BRIDGE_HOST,
    port: int = DEFAULT_BRIDGE_PORT,
    timeout: float = 1.2,
) -> dict[str, Any]:
    """Check whether a live Houdini 22 GUI bridge is listening on localhost."""
    try:
        resp = _send_bridge_rpc({"command": "ping"}, host=host, port=port, timeout=timeout)
        return {
            "ok": True,
            "connected": bool(resp.get("ok")),
            "host": host,
            "port": int(port),
            "houdini_version": str(resp.get("houdini_version") or ""),
            "selection": list(resp.get("selection") or []),
        }
    except OSError:
        return {
            "ok": True,
            "connected": False,
            "host": host,
            "port": int(port),
            "houdini_version": "",
            "selection": [],
            "mode": "headless_only",
        }


def deliver_with_single_undo(
    payload: dict[str, Any],
    *,
    expected_hash: str = "",
    force: bool = False,
    undo_label: str = "MW Studio Deliver",
    host: str = DEFAULT_BRIDGE_HOST,
    port: int = DEFAULT_BRIDGE_PORT,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Deliver a verified HDA/HIP/USD build to live Houdini wrapped in one Undo group."""
    req = {
        "command": "deliver_single_undo",
        "payload": payload,
        "expected_hash": expected_hash,
        "force": bool(force),
        "undo_label": undo_label,
    }
    try:
        return _send_bridge_rpc(req, host=host, port=port, timeout=timeout)
    except OSError as exc:
        return {"ok": False, "connected": False, "reason": "bridge_offline", "error": str(exc)}


def capture_viewport(
    out_path: str | Path,
    *,
    host: str = DEFAULT_BRIDGE_HOST,
    port: int = DEFAULT_BRIDGE_PORT,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Capture the active Houdini 22 viewport to PNG via the live bridge."""
    try:
        return _send_bridge_rpc(
            {"command": "capture_viewport", "out_path": str(Path(out_path).resolve())},
            host=host,
            port=port,
            timeout=timeout,
        )
    except OSError as exc:
        return {"ok": False, "connected": False, "reason": "bridge_offline", "error": str(exc)}


def deliver_verified_run(
    run_manifest: dict[str, Any],
    *,
    asset_dir: str | Path | None = None,
    fx_layer_name: str = "studio_fx",
    expected_hash: str = "",
    force: bool = False,
    host: str = DEFAULT_BRIDGE_HOST,
    port: int = DEFAULT_BRIDGE_PORT,
) -> dict[str, Any]:
    """Deliver to live Houdini (`:9876`) with 1-Undo if open, or export non-destructively in headless mode."""
    st = bridge_status(host=host, port=port)
    if st["connected"]:
        res = deliver_with_single_undo(
            run_manifest,
            expected_hash=expected_hash,
            force=force,
            host=host,
            port=port,
        )
        return {**res, "mode": "live_bridge_1undo"}

    # Headless graceful fallback: export non-destructive `layers/fx/<name>.usda` if asset_dir + preview_usd exist
    fx_layer_out = ""
    preview_usd = str(run_manifest.get("preview_usd") or "").strip()
    if asset_dir and preview_usd and Path(preview_usd).is_file():
        safe_fx = re.sub(r"[^a-z0-9_]+", "_", fx_layer_name.lower()).strip("_") or "studio_fx"
        fx_dir = Path(asset_dir).resolve() / "layers" / "fx"
        fx_dir.mkdir(parents=True, exist_ok=True)
        dst = fx_dir / f"{safe_fx}.usda"
        shutil.copy2(preview_usd, dst)
        fx_layer_out = str(dst)

    return {
        "ok": True,
        "connected": False,
        "mode": "headless_export",
        "hda_file": str(run_manifest.get("hda_file") or ""),
        "showcase_hip": str(run_manifest.get("showcase_hip") or ""),
        "preview_usd": preview_usd,
        "fx_layer_usd": fx_layer_out,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Houdini 22 Live Bridge Client (:9876)")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_st = sub.add_parser("status", help="Check live Houdini 22 bridge status")
    p_st.add_argument("--port", type=int, default=DEFAULT_BRIDGE_PORT)

    p_vp = sub.add_parser("capture", help="Capture live Houdini viewport PNG")
    p_vp.add_argument("--out", required=True)
    p_vp.add_argument("--port", type=int, default=DEFAULT_BRIDGE_PORT)

    args = parser.parse_args(argv)
    if args.cmd == "status":
        print(json.dumps(bridge_status(port=args.port), indent=2))
        return 0
    if args.cmd == "capture":
        res = capture_viewport(args.out, port=args.port)
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
