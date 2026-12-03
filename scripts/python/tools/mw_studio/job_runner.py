"""Modular step-by-step Houdini 22 / ComfyUI / Asset Factory job runner & durable store.

Persists atomic job snapshots under `<library_root>/_index/jobs/<job_id>.json` and
append-only step/log streams under `<library_root>/_index/jobs/<job_id>.events.jsonl`.
Shared by the mw_studio sandbox, video harness and APEX jobs; the record format matches
mw-asset-factory's Import job store, so both can share one `_index/jobs/` folder.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import signal
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

DEFAULT_LIBRARY_ROOT = Path(os.environ.get("USD_LIBRARY_ROOT", "/run/media/tushita/DATA1/usd_library"))
JOB_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{1,63}$")
MAX_LOG_TAIL = 80


def _utc_now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def sanitize_job_id(raw: str) -> str:
    cleaned = str(raw or "").strip()
    if not cleaned or not JOB_ID_RE.match(cleaned):
        raise ValueError(f"Invalid job id: {raw!r}")
    return cleaned


def make_job_id(kind: str = "job") -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", (kind or "job").lower()).strip("_")[:18] or "job"
    ts = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
    return sanitize_job_id(f"{slug}_{ts}_{uuid.uuid4().hex[:6]}")


class JobStore:
    """File-backed durable job registry under `<library_root>/_index/jobs/`."""

    def __init__(self, library_root: str | Path = DEFAULT_LIBRARY_ROOT) -> None:
        self.library_root = Path(library_root).resolve()
        self.jobs_dir = self.library_root / "_index" / "jobs"
        self.jobs_dir.mkdir(parents=True, exist_ok=True)

    def _job_path(self, job_id: str) -> Path:
        jid = sanitize_job_id(job_id)
        p = (self.jobs_dir / f"{jid}.json").resolve()
        if p.parent != self.jobs_dir.resolve():
            raise ValueError(f"Job path escapes jobs_dir: {jid}")
        return p

    def _events_path(self, job_id: str) -> Path:
        jid = sanitize_job_id(job_id)
        p = (self.jobs_dir / f"{jid}.events.jsonl").resolve()
        if p.parent != self.jobs_dir.resolve():
            raise ValueError(f"Events path escapes jobs_dir: {jid}")
        return p

    def _write_atomic(self, job: dict[str, Any]) -> dict[str, Any]:
        jid = sanitize_job_id(job["id"])
        job["updated_at"] = _utc_now()
        dst = self._job_path(jid)
        tmp = dst.with_suffix(f".json.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(job, indent=2), encoding="utf-8")
        tmp.replace(dst)
        return job

    def create_job(
        self,
        *,
        kind: str,
        title: str,
        steps: list[dict[str, Any]],
        meta: dict[str, Any] | None = None,
        job_id: str | None = None,
        pid: int | None = None,
    ) -> dict[str, Any]:
        jid = sanitize_job_id(job_id) if job_id else make_job_id(kind)
        now = _utc_now()
        norm_steps: list[dict[str, Any]] = []
        for idx, s in enumerate(steps):
            sid = str(s.get("id") or f"step_{idx + 1}")
            norm_steps.append(
                {
                    "id": sid,
                    "label": str(s.get("label") or sid),
                    "status": "pending",
                    "started_at": None,
                    "finished_at": None,
                    "elapsed_s": None,
                    "result": None,
                    "error": "",
                }
            )
        job: dict[str, Any] = {
            "id": jid,
            "kind": str(kind or "generic"),
            "title": str(title or jid),
            "status": "queued",
            "created_at": now,
            "updated_at": now,
            "started_at": None,
            "finished_at": None,
            "elapsed_s": 0.0,
            "pid": pid,
            "cancel_requested": False,
            "cancel_mode": "",
            "cancel_reason": "",
            "total_steps": len(norm_steps),
            "completed_steps": 0,
            "progress_pct": 0,
            "current_step": None,
            "steps": norm_steps,
            "meta": dict(meta or {}),
            "result": None,
            "error": "",
            "log_tail": [],
        }
        self._write_atomic(job)
        self.append_event(jid, "job_created", message=f"Queued {job['title']}", data={"total_steps": len(norm_steps)})
        return job

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        p = self._job_path(job_id)
        if not p.is_file():
            return None
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None

    def update_job(self, job: dict[str, Any]) -> dict[str, Any]:
        return self._write_atomic(job)

    def append_event(
        self,
        job_id: str,
        ev_type: str,
        *,
        message: str = "",
        step_id: str = "",
        data: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        ev = {
            "ts": _utc_now(),
            "type": ev_type,
            "step_id": step_id,
            "message": message,
            "data": data or {},
        }
        ep = self._events_path(job_id)
        with ep.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(ev, separators=(",", ":")) + "\n")
        return ev

    def read_events(self, job_id: str, limit: int = 200) -> list[dict[str, Any]]:
        ep = self._events_path(job_id)
        if not ep.is_file():
            return []
        lines = ep.read_text(encoding="utf-8", errors="replace").splitlines()
        out: list[dict[str, Any]] = []
        for raw in lines[-max(1, limit) :]:
            raw = raw.strip()
            if not raw:
                continue
            try:
                out.append(json.loads(raw))
            except json.JSONDecodeError:
                continue
        return out

    def request_cancel(self, job_id: str, *, mode: str = "after_current", reason: str = "") -> dict[str, Any]:
        job = self.get_job(job_id)
        if job is None:
            raise FileNotFoundError(f"Job not found: {job_id}")
        norm_mode = "immediate" if str(mode).lower() == "immediate" else "after_current"
        if job.get("status") in ("done", "failed", "cancelled"):
            return job
        job["cancel_requested"] = True
        job["cancel_mode"] = norm_mode
        job["cancel_reason"] = str(reason or "user_cancel")
        self._write_atomic(job)
        self.append_event(
            job_id,
            "cancel_requested",
            message=f"Cancel requested ({norm_mode})",
            data={"mode": norm_mode, "reason": job["cancel_reason"]},
        )
        if norm_mode == "immediate" and isinstance(job.get("pid"), int) and job["pid"] > 1:
            try:
                os.kill(job["pid"], signal.SIGTERM)
            except OSError:
                pass
        return job

    def is_cancel_requested(self, job_id: str) -> tuple[bool, str]:
        job = self.get_job(job_id)
        if not job:
            return False, ""
        return bool(job.get("cancel_requested")), str(job.get("cancel_mode") or "after_current")

    def list_jobs(
        self,
        *,
        limit: int = 30,
        kind: str | None = None,
        status: str | None = None,
    ) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for p in self.jobs_dir.glob("*.json"):
            if p.name.endswith(".tmp"):
                continue
            try:
                doc = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if kind and doc.get("kind") != kind:
                continue
            if status and doc.get("status") != status:
                continue
            rows.append(doc)
        rows.sort(key=lambda d: str(d.get("updated_at") or d.get("created_at") or ""), reverse=True)
        return rows[: max(1, limit)]


class StepContext:
    """Context passed to each step callback inside `JobRunner.run_steps`."""

    def __init__(self, store: JobStore, job_id: str, step_id: str) -> None:
        self.store = store
        self.job_id = job_id
        self.step_id = step_id

    def log(self, message: str, data: dict[str, Any] | None = None) -> None:
        msg = str(message)
        self.store.append_event(self.job_id, "log", step_id=self.step_id, message=msg, data=data)
        job = self.store.get_job(self.job_id)
        if job is not None:
            tail = list(job.get("log_tail") or [])
            tail.append(f"[{self.step_id}] {msg}")
            job["log_tail"] = tail[-MAX_LOG_TAIL:]
            self.store.update_job(job)

    def should_cancel(self) -> bool:
        cancelled, _mode = self.store.is_cancel_requested(self.job_id)
        return cancelled


class JobRunner:
    """Executes an ordered sequence of modular steps with durable state & cooperative cancel."""

    def __init__(self, store: JobStore) -> None:
        self.store = store

    def run_steps(
        self,
        job_id: str,
        step_callbacks: list[tuple[str, Callable[[StepContext], Any]]],
    ) -> dict[str, Any]:
        jid = sanitize_job_id(job_id)
        job = self.store.get_job(jid)
        if job is None:
            raise FileNotFoundError(f"Job not found: {jid}")

        t_job = time.perf_counter()
        job["status"] = "running"
        job["pid"] = os.getpid()
        job["started_at"] = job.get("started_at") or _utc_now()
        self.store.update_job(job)
        self.store.append_event(jid, "job_started", message=f"Started {job['title']}")

        step_index = {str(s["id"]): i for i, s in enumerate(job.get("steps") or [])}
        step_results: dict[str, Any] = {}

        for step_id, callback in step_callbacks:
            cancelled, cancel_mode = self.store.is_cancel_requested(jid)
            if cancelled:
                job = self.store.get_job(jid) or job
                for s in job.get("steps") or []:
                    if s.get("status") == "pending":
                        s["status"] = "skipped"
                job["status"] = "cancelled"
                job["current_step"] = None
                job["finished_at"] = _utc_now()
                job["elapsed_s"] = round(time.perf_counter() - t_job, 3)
                job["result"] = {"steps": step_results, "cancelled_mode": cancel_mode}
                self.store.update_job(job)
                self.store.append_event(
                    jid,
                    "job_cancelled",
                    message=f"Cancelled cleanly ({cancel_mode}) after {job['completed_steps']}/{job['total_steps']} steps",
                )
                return job

            job = self.store.get_job(jid) or job
            if step_id not in step_index:
                step_index[step_id] = len(job["steps"])
                job["steps"].append(
                    {
                        "id": step_id,
                        "label": step_id,
                        "status": "pending",
                        "started_at": None,
                        "finished_at": None,
                        "elapsed_s": None,
                        "result": None,
                        "error": "",
                    }
                )
                job["total_steps"] = len(job["steps"])

            s_obj = job["steps"][step_index[step_id]]
            s_obj["status"] = "running"
            s_obj["started_at"] = _utc_now()
            job["current_step"] = step_id
            self.store.update_job(job)
            self.store.append_event(jid, "step_start", step_id=step_id, message=f"Running {s_obj['label']}")

            ctx = StepContext(self.store, jid, step_id)
            t_step = time.perf_counter()
            try:
                res = callback(ctx)
            except Exception as exc:  # noqa: BLE001 - step boundary must capture any worker failure into job status
                job = self.store.get_job(jid) or job
                s_obj = job["steps"][step_index[step_id]]
                s_obj["status"] = "failed"
                s_obj["finished_at"] = _utc_now()
                s_obj["elapsed_s"] = round(time.perf_counter() - t_step, 3)
                s_obj["error"] = str(exc)
                job["status"] = "failed"
                job["error"] = f"{step_id}: {exc}"
                job["finished_at"] = _utc_now()
                job["elapsed_s"] = round(time.perf_counter() - t_job, 3)
                self.store.update_job(job)
                self.store.append_event(jid, "job_failed", step_id=step_id, message=str(exc))
                return job

            step_results[step_id] = res
            job = self.store.get_job(jid) or job
            s_obj = job["steps"][step_index[step_id]]
            s_obj["status"] = "done"
            s_obj["finished_at"] = _utc_now()
            s_obj["elapsed_s"] = round(time.perf_counter() - t_step, 3)
            s_obj["result"] = res
            done_n = sum(1 for s in job["steps"] if s.get("status") == "done")
            total_n = max(1, len(job["steps"]))
            job["completed_steps"] = done_n
            job["total_steps"] = len(job["steps"])
            job["progress_pct"] = round((done_n / total_n) * 100)
            job["elapsed_s"] = round(time.perf_counter() - t_job, 3)
            self.store.update_job(job)
            self.store.append_event(
                jid,
                "step_done",
                step_id=step_id,
                message=f"Finished {s_obj['label']} ({s_obj['elapsed_s']}s)",
            )

        job = self.store.get_job(jid) or job
        job["status"] = "done"
        job["current_step"] = None
        job["progress_pct"] = 100
        job["finished_at"] = _utc_now()
        job["elapsed_s"] = round(time.perf_counter() - t_job, 3)
        job["result"] = {"steps": step_results}
        self.store.update_job(job)
        self.store.append_event(jid, "job_done", message=f"Completed {job['title']} in {job['elapsed_s']}s")
        return job


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Modular H22 Job Runner & Store CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_list = sub.add_parser("list", help="List recent jobs")
    p_list.add_argument("--library", default=str(DEFAULT_LIBRARY_ROOT))
    p_list.add_argument("--limit", type=int, default=30)
    p_list.add_argument("--kind", default="")

    p_get = sub.add_parser("get", help="Get one job by id")
    p_get.add_argument("--library", default=str(DEFAULT_LIBRARY_ROOT))
    p_get.add_argument("--job-id", required=True)

    p_ev = sub.add_parser("events", help="Read job events tail")
    p_ev.add_argument("--library", default=str(DEFAULT_LIBRARY_ROOT))
    p_ev.add_argument("--job-id", required=True)
    p_ev.add_argument("--limit", type=int, default=100)

    p_can = sub.add_parser("cancel", help="Request cancel for a job")
    p_can.add_argument("--library", default=str(DEFAULT_LIBRARY_ROOT))
    p_can.add_argument("--job-id", required=True)
    p_can.add_argument("--mode", choices=["after_current", "immediate"], default="after_current")
    p_can.add_argument("--reason", default="cli_cancel")

    args = parser.parse_args(argv)
    store = JobStore(args.library)
    if args.cmd == "list":
        print(json.dumps({"ok": True, "jobs": store.list_jobs(limit=args.limit, kind=args.kind or None)}, indent=2))
        return 0
    if args.cmd == "get":
        job = store.get_job(args.job_id)
        if not job:
            print(json.dumps({"ok": False, "error": "not found"}))
            return 1
        print(json.dumps({"ok": True, "job": job}, indent=2))
        return 0
    if args.cmd == "events":
        print(json.dumps({"ok": True, "events": store.read_events(args.job_id, limit=args.limit)}, indent=2))
        return 0
    if args.cmd == "cancel":
        job = store.request_cancel(args.job_id, mode=args.mode, reason=args.reason)
        print(json.dumps({"ok": True, "job": job}, indent=2))
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
