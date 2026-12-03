"""Automatic verified-repair SFT & DPO dataset logger for Houdini 22 Copilot (`mw-mini-asset-factory`).

Appends deduplicated, secret-scrubbed JSONL rows under:
`~/lab/specialist-factory/datasets/houdini22_copilot/{sft,dpo}.jsonl`
(overridable via `dataset_dir` or `H22_COPILOT_DATASET_DIR` for isolated testing).
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

DEFAULT_DATASET_DIR = Path(
    os.environ.get(
        "H22_COPILOT_DATASET_DIR",
        str(Path.home() / "lab" / "specialist-factory" / "datasets" / "houdini22_copilot"),
    )
)

_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bsk-(?:ant-|proj-|live-|test-)?[A-Za-z0-9_\-]{16,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z\-_]{20,}\b"),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9\-]{16,}\b"),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9\-._~+/=]{16,}"),
    re.compile(r"(?i)\b(?:OPENAI|ANTHROPIC|GEMINI|GOOGLE|HF|HUGGINGFACE|GITHUB)_(?:API_)?(?:KEY|TOKEN)\s*=\s*['\"]?[^\s'\"]+['\"]?"),
)


def scrub_secrets(text: str) -> str:
    """Redact API keys, bearer tokens, and common secret assignments from logged text."""
    out = str(text or "")
    for pat in _SECRET_PATTERNS:
        out = pat.sub("[REDACTED]", out)
    return out


def _resolve_dir(dataset_dir: str | Path | None) -> Path:
    d = Path(dataset_dir) if dataset_dir is not None else DEFAULT_DATASET_DIR
    d = d.expanduser().resolve()
    d.mkdir(parents=True, exist_ok=True)
    return d


def _sha256_key(*parts: str) -> str:
    h = hashlib.sha256()
    for p in parts:
        h.update(p.encode("utf-8", errors="replace"))
        h.update(b"\x00")
    return h.hexdigest()


def _existing_hashes(jsonl_path: Path) -> set[str]:
    seen: set[str] = set()
    if not jsonl_path.is_file():
        return seen
    with jsonl_path.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
                sha = rec.get("sha256")
                if isinstance(sha, str) and sha:
                    seen.add(sha)
            except json.JSONDecodeError:
                continue
    return seen


def _append_dedup_jsonl(jsonl_path: Path, row: dict[str, Any]) -> tuple[bool, bool]:
    """Atomically append `row` if `row['sha256']` is not already present. Returns `(written, duplicate)`."""
    jsonl_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = jsonl_path.with_suffix(jsonl_path.suffix + ".lock")
    with lock_path.open("a+", encoding="utf-8") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            seen = _existing_hashes(jsonl_path)
            if row["sha256"] in seen:
                return False, True
            with jsonl_path.open("a", encoding="utf-8") as out:
                out.write(json.dumps(row, ensure_ascii=False) + "\n")
                out.flush()
                os.fsync(out.fileno())
            return True, False
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


def log_verified_sft(
    *,
    prompt: str,
    code: str,
    domain: str = "general",
    verifier_summary: dict[str, Any] | None = None,
    video_mp4: str | None = None,
    houdini_version: str = "22.0.429",
    dataset_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Append a verified `(prompt -> H22 code)` SFT example to `sft.jsonl`."""
    clean_prompt = scrub_secrets(prompt).strip()
    clean_code = scrub_secrets(code).strip()
    if not clean_prompt or not clean_code:
        return {"ok": False, "written": False, "error": "prompt and code must be non-empty"}

    ds = _resolve_dir(dataset_dir)
    sft_path = ds / "sft.jsonl"
    sha = _sha256_key("sft", domain, clean_prompt, clean_code)
    row = {
        "id": f"sft_{sha[:12]}",
        "sha256": sha,
        "timestamp": datetime.now(UTC).isoformat(),
        "houdini_version": houdini_version,
        "domain": domain,
        "prompt": clean_prompt,
        "code": clean_code,
        "verifier_summary": verifier_summary or {},
        "video_mp4": scrub_secrets(video_mp4 or "") or None,
    }
    written, dup = _append_dedup_jsonl(sft_path, row)
    return {
        "ok": True,
        "written": written,
        "duplicate": dup,
        "sha256": sha,
        "path": str(sft_path),
    }


def log_repair_dpo(
    *,
    prompt: str,
    rejected_code: str,
    chosen_code: str,
    houdini_error: str = "",
    fix_summary: str = "",
    domain: str = "general",
    houdini_version: str = "22.0.429",
    dataset_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Append a verified `(rejected_failed_code, chosen_repaired_code)` DPO pair to `dpo.jsonl`."""
    clean_prompt = scrub_secrets(prompt).strip()
    clean_rej = scrub_secrets(rejected_code).strip()
    clean_cho = scrub_secrets(chosen_code).strip()
    clean_err = scrub_secrets(houdini_error).strip()
    clean_fix = scrub_secrets(fix_summary).strip()
    if not clean_prompt or not clean_rej or not clean_cho:
        return {"ok": False, "written": False, "error": "prompt, rejected_code, and chosen_code must be non-empty"}
    if clean_rej == clean_cho:
        return {"ok": False, "written": False, "error": "rejected_code and chosen_code are identical"}

    ds = _resolve_dir(dataset_dir)
    dpo_path = ds / "dpo.jsonl"
    sha = _sha256_key("dpo", domain, clean_prompt, clean_rej, clean_cho)
    row = {
        "id": f"dpo_{sha[:12]}",
        "sha256": sha,
        "timestamp": datetime.now(UTC).isoformat(),
        "houdini_version": houdini_version,
        "domain": domain,
        "prompt": clean_prompt,
        "rejected": clean_rej,
        "chosen": clean_cho,
        "houdini_error": clean_err,
        "fix_summary": clean_fix,
    }
    written, dup = _append_dedup_jsonl(dpo_path, row)
    return {
        "ok": True,
        "written": written,
        "duplicate": dup,
        "sha256": sha,
        "path": str(dpo_path),
    }


def dataset_stats(dataset_dir: str | Path | None = None) -> dict[str, Any]:
    """Return SFT & DPO pair counts and file locations."""
    ds = Path(dataset_dir).expanduser().resolve() if dataset_dir is not None else DEFAULT_DATASET_DIR.expanduser().resolve()
    sft_p = ds / "sft.jsonl"
    dpo_p = ds / "dpo.jsonl"

    def _count(p: Path) -> int:
        if not p.is_file():
            return 0
        with p.open("r", encoding="utf-8", errors="replace") as fh:
            return sum(1 for ln in fh if ln.strip())

    return {
        "ok": True,
        "dataset_dir": str(ds),
        "sft_path": str(sft_p),
        "dpo_path": str(dpo_p),
        "sft_count": _count(sft_p),
        "dpo_count": _count(dpo_p),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Houdini 22 Copilot SFT/DPO dataset logger")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_st = sub.add_parser("stats", help="Show SFT/DPO counts")
    p_st.add_argument("--dataset-dir", default=None)
    args = parser.parse_args(argv)

    if args.cmd == "stats":
        print(json.dumps(dataset_stats(args.dataset_dir), indent=2))
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
