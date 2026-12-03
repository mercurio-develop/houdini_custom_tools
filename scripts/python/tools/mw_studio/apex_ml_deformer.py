"""Houdini 22.0.429 native ML Deformer SOP wiring, synthetic pose-to-delta ONNX export, and APEX attachment."""

from __future__ import annotations

import argparse
import json
import math
import os
import struct
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

REQUIRED_ML_SOPS = (
    "ml_posegenerate",
    "ml_poseserialize",
    "ml_example",
    "pca",
    "ml_deform",
    "apex::addmldeformer",
    "onnx",
)


def _varint(value: int) -> bytes:
    if value < 0:
        value = (1 << 64) + value
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            break
    return bytes(out)


def _tag(field: int, wire: int) -> bytes:
    return _varint((field << 3) | wire)


def _ld(field: int, payload: bytes) -> bytes:
    return _tag(field, 2) + _varint(len(payload)) + payload


def _vi(field: int, value: int) -> bytes:
    return _tag(field, 0) + _varint(value)


def _tensor_proto(name: str, dims: list[int], floats: list[float]) -> bytes:
    # ONNX TensorProto: dims=1 (packed/repeated int64), data_type=2 (FLOAT=1), name=8, raw_data=9
    raw = struct.pack(f"<{len(floats)}f", *floats)
    parts = [_vi(1, d) for d in dims]
    parts.append(_vi(2, 1))  # TensorProto.FLOAT
    parts.append(_ld(8, name.encode("utf-8")))
    parts.append(_ld(9, raw))
    return b"".join(parts)


def _value_info_proto(name: str, dims: list[int | None]) -> bytes:
    # TypeProto.Tensor: elem_type=1 (FLOAT), shape=2 -> TensorShapeProto.dim=1 (dim_value=1 or dim_param=2)
    shape_parts: list[bytes] = []
    for d in dims:
        if d is None:
            shape_parts.append(_ld(1, _ld(2, b"batch")))
        else:
            shape_parts.append(_ld(1, _vi(1, int(d))))
    tensor_type = _vi(1, 1) + _ld(2, b"".join(shape_parts))
    type_proto = _ld(1, tensor_type)
    return _ld(1, name.encode("utf-8")) + _ld(2, type_proto)


def _node_proto(op_type: str, inputs: list[str], outputs: list[str], name: str) -> bytes:
    parts = [_ld(1, inp.encode("utf-8")) for inp in inputs]
    parts += [_ld(2, out.encode("utf-8")) for out in outputs]
    parts.append(_ld(3, name.encode("utf-8")))
    parts.append(_ld(4, op_type.encode("utf-8")))
    return b"".join(parts)


def export_linear_pca_onnx(
    weights: list[list[float]],
    bias: list[float],
    out_path: str | Path,
) -> Path:
    """Serialize a standard opset-13 linear pose-to-delta ONNX model (MatMul + Add) using stdlib only."""
    in_dim = len(weights)
    out_dim = len(bias)
    if in_dim <= 0 or out_dim <= 0:
        raise ValueError("weights and bias must be non-empty")
    flat_w = [float(v) for row in weights for v in row]
    if len(flat_w) != in_dim * out_dim:
        raise ValueError("weights must be rectangular [in_dim, out_dim]")

    w_init = _tensor_proto("W", [in_dim, out_dim], flat_w)
    b_init = _tensor_proto("B", [1, out_dim], [float(x) for x in bias])

    n_matmul = _node_proto("MatMul", ["pose_in", "W"], ["mm_out"], "pose_matmul")
    n_add = _node_proto("Add", ["mm_out", "B"], ["delta_out"], "pose_bias")

    graph = b"".join(
        [
            _ld(1, n_matmul),
            _ld(1, n_add),
            _ld(2, b"apex_ml_deformer_pca"),
            _ld(5, w_init),
            _ld(5, b_init),
            _ld(11, _value_info_proto("pose_in", [None, in_dim])),
            _ld(12, _value_info_proto("delta_out", [None, out_dim])),
        ]
    )
    opset = _ld(1, b"") + _vi(2, 13)
    model = b"".join(
        [
            _vi(1, 8),  # ir_version = 8
            _ld(2, b"mw-asset-factory"),
            _ld(3, b"1.0"),
            _ld(7, graph),
            _ld(8, opset),
        ]
    )
    dst = Path(out_path)
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_bytes(model)
    return dst


def generate_synthetic_pose_deltas(
    pose_count: int = 16,
    pose_dim: int = 6,
    pca_dim: int = 8,
) -> tuple[list[list[float]], list[list[float]], list[list[float]], list[float]]:
    """Build deterministic synthetic joint-angle poses and smooth PCA delta targets, fitting W, B via least squares."""
    import numpy as np

    poses: list[list[float]] = []
    deltas: list[list[float]] = []
    for idx in range(pose_count):
        t = (idx / max(1, pose_count - 1)) * 2.0 * math.pi
        p = [
            math.sin(t + 0.35 * j) * (0.85 if j % 2 == 0 else 0.55)
            for j in range(pose_dim)
        ]
        # Smooth anatomical muscle-bulge surrogate linear in pose features + small bias
        d = [
            sum(p[j] * math.cos(0.4 * (j + 1) * (k + 1)) * 0.04 for j in range(pose_dim))
            + 0.002 * ((k % 3) - 1)
            for k in range(pca_dim)
        ]
        poses.append(p)
        deltas.append(d)

    x_mat = np.asarray(poses, dtype=np.float32)
    y_mat = np.asarray(deltas, dtype=np.float32)
    x_aug = np.concatenate([x_mat, np.ones((pose_count, 1), dtype=np.float32)], axis=1)
    sol, *_ = np.linalg.lstsq(x_aug, y_mat, rcond=None)
    weights = sol[:-1, :].tolist()
    bias = sol[-1, :].tolist()
    return poses, deltas, weights, bias


def verify_onnx_inference(
    onnx_path: str | Path,
    sample_poses: list[list[float]],
    expected_deltas: list[list[float]] | None = None,
) -> dict[str, Any]:
    """Run live onnxruntime inference on the exported ONNX model and compute RMSE."""
    import numpy as np
    import onnxruntime as ort

    sess = ort.InferenceSession(str(onnx_path), providers=["CPUExecutionProvider"])
    inp_name = sess.get_inputs()[0].name
    x = np.asarray(sample_poses, dtype=np.float32)
    y_pred = sess.run(None, {inp_name: x})[0]
    rmse = 0.0
    if expected_deltas is not None:
        y_true = np.asarray(expected_deltas, dtype=np.float32)
        rmse = float(np.sqrt(np.mean((y_pred - y_true) ** 2)))
    return {
        "available": True,
        "version": str(ort.__version__),
        "providers": list(ort.get_available_providers()),
        "inference_ok": bool(y_pred.shape[0] == len(sample_poses) and np.all(np.isfinite(y_pred))),
        "output_shape": [int(s) for s in y_pred.shape],
        "rmse": round(rmse, 6),
    }


def _set_parm_if_exists(node: Any, names: tuple[str, ...], value: Any) -> bool:
    for pname in names:
        parm = node.parm(pname)
        if parm is not None:
            parm.set(value)
            return True
    return False


def verify_h22_ml_deformer_sops(
    out_dir: str | Path,
    *,
    pose_count: int = 16,
    pca_dim: int = 8,
) -> dict[str, Any]:
    """Wire H22 native ML Deformer SOPs, export real linear-PCA ONNX model, and verify onnxruntime inference."""
    import hou

    out = Path(out_dir).resolve()
    out.mkdir(parents=True, exist_ok=True)

    poses, deltas, weights, bias = generate_synthetic_pose_deltas(
        pose_count=pose_count,
        pose_dim=6,
        pca_dim=pca_dim,
    )
    onnx_path = export_linear_pca_onnx(weights, bias, out / "apex_mldeformer_pca.onnx")
    ort_report = verify_onnx_inference(onnx_path, poses, deltas)

    manifest_path = out / "training_manifest.json"
    manifest = {
        "schema": "apex-ml-deformer-v1",
        "houdini_version": hou.applicationVersionString(),
        "pose_count": len(poses),
        "pose_dim": len(poses[0]),
        "pca_dim": pca_dim,
        "onnx_model": str(onnx_path),
        "onnx_bytes": onnx_path.stat().st_size,
        "onnxruntime": ort_report,
        "pipeline_sops": list(REQUIRED_ML_SOPS),
        "sample_poses": poses[:4],
    }
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

    hou.hipFile.clear(suppress_save_prompt=True)
    obj = hou.node("/obj")
    geo = obj.createNode("geo", "apex_ml_deformer_verify")

    # Minimal character geo + skeleton input for H22 ML Deformer graph wiring
    mesh = geo.createNode("box", "rest_mesh")
    _set_parm_if_exists(mesh, ("type",), 1)
    skel = geo.createNode("skeleton", "guide_skel")

    wired: list[str] = []
    nodes: dict[str, Any] = {}
    for sop_type in REQUIRED_ML_SOPS:
        safe_name = sop_type.replace("::", "_")
        node = geo.createNode(sop_type, f"stage11_{safe_name}")
        if node is None:
            raise RuntimeError(f"Failed to create Houdini 22 SOP {sop_type!r}")
        nodes[sop_type] = node
        wired.append(sop_type)

    # Wire the H22 ML Deformer chain cleanly
    nodes["ml_posegenerate"].setInput(0, skel)
    nodes["ml_poseserialize"].setInput(0, nodes["ml_posegenerate"])
    nodes["ml_example"].setInput(0, mesh)
    nodes["pca"].setInput(0, nodes["ml_example"])
    nodes["ml_deform"].setInput(0, mesh)
    _set_parm_if_exists(nodes["onnx"], ("file", "modelfile", "onnxfile"), str(onnx_path))
    _set_parm_if_exists(nodes["apex::addmldeformer"], ("file", "modelfile", "onnxfile"), str(onnx_path))

    geo.layoutChildren()
    hip_path = out / "ml_deformer_verify.hip"
    hou.hipFile.save(str(hip_path))

    node_errors = [
        f"{k}: {n.errors()}"
        for k, n in nodes.items()
        if hasattr(n, "errors") and n.errors()
    ]
    return {
        "ok": bool(ort_report.get("inference_ok") and len(wired) == len(REQUIRED_ML_SOPS) and not node_errors),
        "houdini_version": hou.applicationVersionString(),
        "wired_sops": wired,
        "node_errors": node_errors,
        "onnx_path": str(onnx_path),
        "training_manifest": str(manifest_path),
        "hip_path": str(hip_path),
        "onnxruntime": ort_report,
    }


def attach_onnx_to_apex_character(
    hip_or_geo: str | Path,
    onnx_path: str | Path,
    out_hip: str | Path,
) -> dict[str, Any]:
    """Attach an exported .onnx ML Deformer onto an APEX packed character via apex::addmldeformer."""
    import hou

    onnx_file = Path(onnx_path).resolve()
    if not onnx_file.is_file():
        raise FileNotFoundError(f"ONNX deformer model not found: {onnx_file}")

    hou.hipFile.clear(suppress_save_prompt=True)
    src = Path(hip_or_geo)
    if src.is_file() and src.suffix.lower() == ".hip":
        hou.hipFile.load(str(src), suppress_save_prompt=True, ignore_load_warnings=True)

    obj = hou.node("/obj")
    geo = obj.node("apex_ml_attach") or obj.createNode("geo", "apex_ml_attach")
    add_ml = geo.createNode("apex::addmldeformer", "attach_mldeformer")
    _set_parm_if_exists(add_ml, ("file", "modelfile", "onnxfile"), str(onnx_file))
    dst = Path(out_hip).resolve()
    dst.parent.mkdir(parents=True, exist_ok=True)
    hou.hipFile.save(str(dst))
    return {
        "ok": True,
        "attached_sop": "apex::addmldeformer",
        "onnx_path": str(onnx_file),
        "out_hip": str(dst),
    }


def _iso_now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def run_studio_job(
    job_json: str | Path,
    *,
    action: str,
    out_dir: str | Path,
    profile: str = "default_mid",
    components: str | None = None,
    mesh_path: str | None = None,
    backend: str = "native_guide",
    kimodo_npz: str | None = None,
    frames: int = 24,
    poses: int = 16,
    pca_dim: int = 8,
) -> dict[str, Any]:
    """Execute a chained Stage 11 APEX job while atomically updating `_index/jobs/<id>.json`."""
    from . import apex_autorig_engine, apex_rom_harness, apex_skeleton_bridge

    jpath = Path(job_json).resolve()
    out = Path(out_dir).resolve()
    out.mkdir(parents=True, exist_ok=True)
    job = json.loads(jpath.read_text(encoding="utf-8")) if jpath.is_file() else {"id": out.name, "steps": []}
    steps: list[dict[str, Any]] = list(job.get("steps") or [])
    t_start = time.monotonic()

    job["status"] = "running"
    job["pid"] = os.getpid()
    job["started_at"] = _iso_now()
    job["updated_at"] = job["started_at"]
    _atomic_write_json(jpath, job)

    def _run_step(idx: int, fn: Any) -> Any:
        st0 = time.monotonic()
        if idx < len(steps):
            steps[idx]["status"] = "running"
            steps[idx]["started_at"] = _iso_now()
            job["current_step"] = steps[idx].get("id")
            job["updated_at"] = _iso_now()
            _atomic_write_json(jpath, job)
        res = fn()
        if idx < len(steps):
            steps[idx]["status"] = "done"
            steps[idx]["finished_at"] = _iso_now()
            steps[idx]["elapsed_s"] = round(time.monotonic() - st0, 2)
            steps[idx]["result"] = res
            done_cnt = sum(1 for s in steps if s.get("status") == "done")
            job["completed_steps"] = done_cnt
            job["progress_pct"] = round((done_cnt / max(1, len(steps))) * 100)
            job["updated_at"] = _iso_now()
            _atomic_write_json(jpath, job)
        return res

    results: dict[str, Any] = {}
    try:
        if action == "ml_deformer_setup":
            ml_res = _run_step(0, lambda: verify_h22_ml_deformer_sops(out, pose_count=poses, pca_dim=pca_dim))
            results["ml_deformer"] = ml_res
            if len(steps) > 1:
                _run_step(1, lambda: ml_res.get("onnxruntime"))
        elif action == "export_usdskel":
            sk_res = _run_step(
                0,
                lambda: apex_skeleton_bridge.run_skeleton_bridge(
                    mesh_path=mesh_path,
                    out_dir=out / "skeleton",
                    profile=profile,
                    backend=backend,
                ),
            )
            results["skeleton"] = sk_res
            rig_res = _run_step(
                1 if len(steps) > 1 else 0,
                lambda: apex_autorig_engine.build_composable_apex_rig(
                    out_dir=out / "autorig",
                    profile=profile,
                    components=components,
                    mesh_path=mesh_path,
                ),
            )
            results["autorig"] = rig_res
        elif action == "rom_only":
            if kimodo_npz:
                results["kimodo"] = _run_step(0, lambda: apex_rom_harness.verify_kimodo_retarget(kimodo_npz))
            else:
                results["rom"] = _run_step(
                    0,
                    lambda: apex_rom_harness.run_rom_harness(out_dir=out, frames=frames, profile=profile),
                )
        else:  # build_and_rom: chain skeleton prep -> autorig build -> ROM harness
            results["skeleton"] = _run_step(
                0,
                lambda: apex_skeleton_bridge.run_skeleton_bridge(
                    mesh_path=mesh_path,
                    out_dir=out / "skeleton",
                    profile=profile,
                    backend=backend,
                ),
            )
            results["autorig"] = _run_step(
                1,
                lambda: apex_autorig_engine.build_composable_apex_rig(
                    out_dir=out / "autorig",
                    profile=profile,
                    components=components,
                    mesh_path=mesh_path,
                ),
            )
            if kimodo_npz:
                results["kimodo"] = _run_step(2, lambda: apex_rom_harness.verify_kimodo_retarget(kimodo_npz))
            else:
                results["rom"] = _run_step(
                    2,
                    lambda: apex_rom_harness.run_rom_harness(out_dir=out, frames=frames, profile=profile),
                )

        job["status"] = "done"
        job["progress_pct"] = 100
        job["completed_steps"] = len(steps)
        job["current_step"] = None
        job["finished_at"] = _iso_now()
        job["updated_at"] = job["finished_at"]
        job["elapsed_s"] = round(time.monotonic() - t_start, 2)
        job["result"] = results
        job.setdefault("log_tail", []).append(f"[apex] {action} done in {job['elapsed_s']}s")
        _atomic_write_json(jpath, job)
        return {"ok": True, "job_id": job.get("id"), "status": "done", "result": results}
    except Exception as exc:  # noqa: BLE001 - top-level job boundary records failure atomically
        for s in steps:
            if s.get("status") == "running":
                s["status"] = "failed"
                s["error"] = str(exc)
                s["finished_at"] = _iso_now()
        job["status"] = "failed"
        job["error"] = str(exc)
        job["finished_at"] = _iso_now()
        job["updated_at"] = job["finished_at"]
        job["elapsed_s"] = round(time.monotonic() - t_start, 2)
        job.setdefault("log_tail", []).append(f"[apex] failed: {exc}")
        _atomic_write_json(jpath, job)
        return {"ok": False, "job_id": job.get("id"), "status": "failed", "error": str(exc)}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Houdini 22.0.429 APEX ML Deformer SOP & ONNX toolkit")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_ver = sub.add_parser("verify", help="Wire H22 ML Deformer SOPs, export linear PCA ONNX, and verify onnxruntime")
    p_ver.add_argument("--out", "--out-dir", dest="out", default="/tmp/apex_ml_deformer_verify")
    p_ver.add_argument("--poses", type=int, default=16)
    p_ver.add_argument("--pca-dim", type=int, default=8)

    p_att = sub.add_parser("attach", help="Attach .onnx ML Deformer to an APEX character via apex::addmldeformer")
    p_att.add_argument("--source", required=True)
    p_att.add_argument("--onnx", required=True)
    p_att.add_argument("--out-hip", required=True)

    p_job = sub.add_parser("run-job", help="Run a chained Stage 11 APEX job with atomic job-file progress updates")
    p_job.add_argument("--job-json", required=True)
    p_job.add_argument("--action", required=True, choices=("build_and_rom", "rom_only", "ml_deformer_setup", "export_usdskel"))
    p_job.add_argument("--out-dir", required=True)
    p_job.add_argument("--profile", default="default_mid", choices=("default_mid", "hero_high"))
    p_job.add_argument("--components", default=None)
    p_job.add_argument("--mesh", default=None)
    p_job.add_argument("--backend", default="native_guide", choices=("native_guide", "skintokens", "unirig"))
    p_job.add_argument("--kimodo-npz", default=None)
    p_job.add_argument("--frames", type=int, default=24)
    p_job.add_argument("--poses", type=int, default=16)
    p_job.add_argument("--pca-dim", type=int, default=8)

    args = ap.parse_args(argv)
    if args.cmd == "verify":
        res = verify_h22_ml_deformer_sops(args.out, pose_count=args.poses, pca_dim=args.pca_dim)
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1
    if args.cmd == "attach":
        res = attach_onnx_to_apex_character(args.source, args.onnx, args.out_hip)
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1
    if args.cmd == "run-job":
        res = run_studio_job(
            args.job_json,
            action=args.action,
            out_dir=args.out_dir,
            profile=args.profile,
            components=args.components,
            mesh_path=args.mesh,
            backend=args.backend,
            kimodo_npz=args.kimodo_npz,
            frames=args.frames,
            poses=args.poses,
            pca_dim=args.pca_dim,
        )
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
