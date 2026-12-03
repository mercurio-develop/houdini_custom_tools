"""Cook-checked in-place VEX wrangle patcher with stale-hash guard and automatic rollback.

Snapshots the target wrangle snippet (and any modified parameters), verifies `expected_sha256`
so concurrent hand-edits are never silently overwritten, wraps the mutation in a single
`hou.undos.group`, cooks the node to verify zero VEX/runtime errors, and automatically rolls
back verbatim if compilation or cooking fails.
"""

from __future__ import annotations

import contextlib
import hashlib
from typing import Any


def _snippet_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def get_wrangle_state(node_path: str) -> dict[str, Any]:
    """Read current snippet, SHA-256 hash, and cook status of a Houdini VEX wrangle node."""
    import hou

    node = hou.node(node_path)
    if node is None:
        return {"ok": False, "error": f"Node not found: {node_path}"}
    parm = node.parm("snippet")
    if parm is None:
        return {"ok": False, "error": f"Node {node_path} has no 'snippet' VEX parameter"}

    snippet = str(parm.eval() or "")
    return {
        "ok": True,
        "node": node.path(),
        "type": node.type().name(),
        "snippet": snippet,
        "sha256": _snippet_sha256(snippet),
        "errors": list(node.errors()),
        "warnings": list(node.warnings()),
    }


def patch_vex_wrangle(
    node_path: str,
    new_snippet: str,
    *,
    expected_sha256: str | None = None,
    parm_updates: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Safely patch a VEX wrangle snippet with stale-hash guard, cook verification, and auto-rollback."""
    import hou

    node = hou.node(node_path)
    if node is None:
        return {"ok": False, "reason": "not_found", "error": f"Node not found: {node_path}", "rolled_back": False}

    snippet_parm = node.parm("snippet")
    if snippet_parm is None:
        return {
            "ok": False,
            "reason": "no_snippet_parm",
            "error": f"Node {node_path} has no 'snippet' parameter",
            "rolled_back": False,
        }

    orig_snippet = str(snippet_parm.eval() or "")
    orig_sha = _snippet_sha256(orig_snippet)

    if expected_sha256 and expected_sha256 != orig_sha:
        return {
            "ok": False,
            "reason": "stale_hash",
            "error": "Wrangle snippet changed since inspection; refresh before patching",
            "expected_sha256": expected_sha256,
            "actual_sha256": orig_sha,
            "cooked": False,
            "rolled_back": False,
        }

    orig_parms: dict[str, Any] = {}
    for pname in parm_updates or {}:
        p = node.parm(pname)
        if p is not None:
            orig_parms[pname] = p.eval()

    def _restore() -> None:
        snippet_parm.set(orig_snippet)
        for pname, val in orig_parms.items():
            p = node.parm(pname)
            if p is not None:
                p.set(val)
        with contextlib.suppress(Exception):
            node.cook(force=True)
            if hasattr(node, "geometry"):
                node.geometry()

    cook_errors: list[str] = []
    with hou.undos.group(f"MW Studio Patch VEX ({node.name()})"):
        snippet_parm.set(new_snippet)
        for pname, val in (parm_updates or {}).items():
            p = node.parm(pname)
            if p is not None:
                p.set(val)

        try:
            node.cook(force=True)
            if hasattr(node, "geometry"):
                node.geometry()
            cook_errors.extend(node.errors())
        except Exception as exc:  # noqa: BLE001
            cook_errors.append(str(exc))

    if cook_errors:
        _restore()
        return {
            "ok": False,
            "reason": "cook_failed",
            "cooked": False,
            "rolled_back": True,
            "errors": cook_errors,
            "restored_sha256": orig_sha,
        }

    new_sha = _snippet_sha256(new_snippet)
    return {
        "ok": True,
        "reason": "patched",
        "node": node.path(),
        "cooked": True,
        "rolled_back": False,
        "old_sha256": orig_sha,
        "new_sha256": new_sha,
        "warnings": list(node.warnings()),
    }
