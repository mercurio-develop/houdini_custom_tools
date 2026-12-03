"""Local ComfyUI client + single-GPU guard for mw_studio.

Subset of mw-asset-factory `kitbash/comfy.py` @ dev 1f9292e: health, VRAM query, the exclusive-GPU guard and the edit workflow.
"""

from __future__ import annotations

import contextlib
import copy
import fcntl
import glob
import json
import mimetypes
import os
import shutil
import ssl
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

DEFAULT_COMFY_URL = "http://127.0.0.1:8188"


DEFAULT_COMFY_CLOUD_URL = "https://cloud.comfy.org"


DEFAULT_KEYS_ENV = os.path.expanduser("~/.config/workstation/keys.env")


DEFAULT_CA_BUNDLE = "/etc/ssl/certs/ca-certificates.crt"


DEFAULT_COMFY_DIR = os.path.expanduser("~/ComfyUI")


DEFAULT_GPU_LOCK_PATH = "/tmp/kb_gpu_exclusive.lock"


MW_SHARING_LORA_SERVICE = "mw-sharing-lora.service"


DEFAULT_WORKFLOW_DIR = os.path.expanduser("~/comfyui-workflows/niflheim")


DEFAULT_EDIT_WORKFLOW = os.path.join(DEFAULT_WORKFLOW_DIR, "01_edit.api.json")


def _load_keys_env(keys_path: str = DEFAULT_KEYS_ENV) -> dict[str, str]:
    """Read only ComfyUI keys from keys.env if present (never logs or echoes values)."""
    found: dict[str, str] = {}
    if not os.path.isfile(keys_path):
        return found
    allowed = {"COMFY_API_KEY", "COMFY_CLOUD_API_KEY", "COMFY_BASE_URL", "COMFY_URL"}
    with contextlib.suppress(OSError), open(keys_path, encoding="utf-8") as fh:
        for raw_line in fh:
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[7:].strip()
            if "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            if k not in allowed:
                continue
            v = v.strip().strip('"').strip("'")
            if v:
                found[k] = v
    return found


def is_cloud_url(base_url: str) -> bool:
    """Return True when base_url targets ComfyUI Cloud (or remote HTTPS Comfy endpoint)."""
    parsed = urllib.parse.urlparse(base_url.strip())
    host = (parsed.hostname or "").lower()
    if host in ("", "127.0.0.1", "localhost", "::1"):
        return False
    return parsed.scheme == "https" or host.endswith("comfy.org")


def resolve_comfy_config(
    base_url: str | None = None,
    api_key: str | None = None,
    prefer_cloud: bool = False,
) -> tuple[str, str | None, bool]:
    """Resolve (base_url, api_key, is_cloud) from args, env, or ~/.config/workstation/keys.env."""
    env_key = os.environ.get("COMFY_API_KEY") or os.environ.get("COMFY_CLOUD_API_KEY")
    env_url = os.environ.get("COMFY_BASE_URL") or os.environ.get("COMFY_URL")
    file_vars = _load_keys_env() if (not env_key or (prefer_cloud and not env_url)) else {}

    resolved_key = api_key or env_key or file_vars.get("COMFY_API_KEY") or file_vars.get("COMFY_CLOUD_API_KEY")
    if base_url:
        resolved_url = base_url
    elif prefer_cloud:
        resolved_url = env_url or file_vars.get("COMFY_BASE_URL") or file_vars.get("COMFY_URL") or DEFAULT_COMFY_CLOUD_URL
    else:
        resolved_url = DEFAULT_COMFY_URL

    resolved_url = resolved_url.rstrip("/")
    cloud = is_cloud_url(resolved_url)
    return resolved_url, (resolved_key if cloud else None), cloud


def _api_prefix(base_url: str) -> str:
    return "/api" if is_cloud_url(base_url) else ""


def _auth_headers(base_url: str, api_key: str | None = None) -> dict[str, str]:
    headers: dict[str, str] = {"User-Agent": "houdini-kitbash/1.0"}
    if is_cloud_url(base_url):
        _url, resolved_key, _cloud = resolve_comfy_config(base_url=base_url, api_key=api_key, prefer_cloud=True)
        if resolved_key:
            headers["X-API-Key"] = resolved_key
    return headers


def _ssl_context() -> ssl.SSLContext:
    if os.path.isfile(DEFAULT_CA_BUNDLE):
        return ssl.create_default_context(cafile=DEFAULT_CA_BUNDLE)
    return ssl.create_default_context()


class _StripAuthOnCrossOriginRedirect(urllib.request.HTTPRedirectHandler):
    """Strip X-API-Key/Authorization when redirecting to pre-signed cloud storage URLs."""

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_req is None:
            return None
        old_host = urllib.parse.urlparse(req.full_url).netloc.lower()
        new_host = urllib.parse.urlparse(newurl).netloc.lower()
        if old_host != new_host:
            for h in ("X-API-Key", "X-api-key", "Authorization"):
                new_req.remove_header(h)
                new_req.unredirected_hdrs.pop(h, None)
        return new_req


def _http_request(
    url: str,
    method: str = "GET",
    data: bytes | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 30.0,
) -> tuple[int, bytes]:
    merged_headers = dict(headers or {})
    merged_headers.setdefault("User-Agent", "houdini-kitbash/1.0")
    req = urllib.request.Request(url, data=data, headers=merged_headers, method=method)
    opener = urllib.request.build_opener(
        _StripAuthOnCrossOriginRedirect(),
        urllib.request.HTTPSHandler(context=_ssl_context()),
    )
    try:
        with opener.open(req, timeout=timeout) as resp:
            return int(resp.status), resp.read()
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")[:500]
        raise RuntimeError(f"ComfyUI HTTP {exc.code} on {method} {url}: {body}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"ComfyUI connection error on {method} {url}: {exc.reason}") from exc


def _http_json(
    url: str,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 30.0,
) -> Any:
    raw_data: bytes | None = None
    req_headers: dict[str, str] = dict(headers or {})
    if payload is not None:
        raw_data = json.dumps(payload).encode("utf-8")
        req_headers["Content-Type"] = "application/json"
    _status, body = _http_request(url, method=method, data=raw_data, headers=req_headers, timeout=timeout)
    if not body or not body.strip():
        return None
    return json.loads(body.decode("utf-8"))


def is_comfy_alive(
    base_url: str = DEFAULT_COMFY_URL,
    timeout: float = 5.0,
    api_key: str | None = None,
) -> bool:
    try:
        prefix = _api_prefix(base_url)
        _http_json(
            f"{base_url.rstrip('/')}{prefix}/system_stats",
            headers=_auth_headers(base_url, api_key),
            timeout=timeout,
        )
        return True
    except Exception:  # noqa: BLE001
        return False


def upload_image(
    base_url: str,
    image_path: str,
    overwrite: bool = True,
    api_key: str | None = None,
) -> str:
    """Upload a local image to ComfyUI (local or Cloud) input storage and return its filename."""
    img_abs = os.path.abspath(image_path)
    if not os.path.isfile(img_abs):
        raise ValueError(f"image not found: {img_abs}")

    boundary = f"----KitbashBoundary{uuid.uuid4().hex}"
    upload_name = f"kb_{uuid.uuid4().hex[:8]}_{os.path.basename(img_abs)}"
    mime = mimetypes.guess_type(img_abs)[0] or "application/octet-stream"
    with open(img_abs, "rb") as fh:
        file_bytes = fh.read()

    parts: list[bytes] = [
        f"--{boundary}\r\n".encode(),
        f'Content-Disposition: form-data; name="image"; filename="{upload_name}"\r\n'.encode(),
        f"Content-Type: {mime}\r\n\r\n".encode(),
        file_bytes,
        b"\r\n",
        f"--{boundary}\r\n".encode(),
        b'Content-Disposition: form-data; name="type"\r\n\r\ninput\r\n',
        f"--{boundary}\r\n".encode(),
        f'Content-Disposition: form-data; name="overwrite"\r\n\r\n{"true" if overwrite else "false"}\r\n'.encode(),
        f"--{boundary}--\r\n".encode(),
    ]
    body = b"".join(parts)
    headers = {
        **_auth_headers(base_url, api_key),
        "Content-Type": f"multipart/form-data; boundary={boundary}",
    }
    prefix = _api_prefix(base_url)
    _status, resp_bytes = _http_request(
        f"{base_url.rstrip('/')}{prefix}/upload/image",
        method="POST",
        data=body,
        headers=headers,
        timeout=90.0,
    )
    resp = json.loads(resp_bytes.decode("utf-8"))
    name = str(resp["name"])
    subfolder = str(resp.get("subfolder") or "")
    return f"{subfolder}/{name}" if subfolder else name


def _fetch_cloud_history(
    base: str,
    prompt_id: str,
    headers: dict[str, str],
) -> dict[str, Any]:
    """Fetch a completed job's history entry from ComfyUI Cloud (/api/history_v2)."""
    for path in (f"/api/history_v2/{prompt_id}", "/api/history_v2"):
        with contextlib.suppress(RuntimeError):
            hist = _http_json(f"{base}{path}", headers=headers, timeout=30.0)
            if isinstance(hist, dict):
                if prompt_id in hist and isinstance(hist[prompt_id], dict):
                    return hist[prompt_id]
                if "outputs" in hist:
                    return hist
                # Some v2 responses wrap entries in {"history": {...}} or {"jobs": [...]}
                inner = hist.get("history")
                if isinstance(inner, dict) and prompt_id in inner:
                    return inner[prompt_id]
    raise RuntimeError(f"ComfyUI Cloud history entry not found for {prompt_id}")


def queue_and_wait(
    base_url: str,
    graph: dict[str, Any],
    timeout: float = 600.0,
    poll_interval: float = 0.5,
    api_key: str | None = None,
) -> dict[str, Any]:
    """Queue a ComfyUI API graph (local or Cloud) and wait until completion."""
    base = base_url.rstrip("/")
    cloud = is_cloud_url(base)
    prefix = _api_prefix(base)
    headers = _auth_headers(base, api_key)

    resp = _http_json(
        f"{base}{prefix}/prompt",
        method="POST",
        payload={"prompt": graph, "client_id": uuid.uuid4().hex},
        headers=headers,
        timeout=45.0,
    )
    if not isinstance(resp, dict) or "prompt_id" not in resp:
        raise RuntimeError(f"unexpected /prompt response: {resp}")
    if resp.get("node_errors"):
        raise RuntimeError(f"ComfyUI node_errors: {json.dumps(resp['node_errors'])[:400]}")

    prompt_id = str(resp["prompt_id"])
    deadline = time.time() + timeout
    step_sleep = max(poll_interval, 1.5) if cloud else poll_interval

    if cloud:
        while time.time() < deadline:
            st = _http_json(f"{base}/api/job/{prompt_id}/status", headers=headers, timeout=30.0)
            status_val = str((st or {}).get("status") or "").lower()
            if status_val in ("completed", "success"):
                return _fetch_cloud_history(base, prompt_id, headers)
            if status_val in ("failed", "error", "cancelled"):
                raise RuntimeError(f"ComfyUI Cloud job {prompt_id} {status_val}: {str(st)[:400]}")
            time.sleep(step_sleep)
        raise RuntimeError(f"ComfyUI Cloud job {prompt_id} timed out after {timeout}s")

    while time.time() < deadline:
        hist = _http_json(f"{base}/history/{prompt_id}", headers=headers, timeout=30.0)
        if isinstance(hist, dict) and prompt_id in hist:
            entry = hist[prompt_id]
            status = entry.get("status", {})
            if status.get("status_str") == "error":
                raise RuntimeError(f"ComfyUI execution error for {prompt_id}: {str(status)[:400]}")
            if status.get("completed") or entry.get("outputs"):
                return entry
        time.sleep(step_sleep)
    raise RuntimeError(f"ComfyUI prompt {prompt_id} timed out after {timeout}s")


def _extract_output_item(
    history_entry: dict[str, Any],
    node_id: str | None = None,
    extensions: tuple[str, ...] | None = None,
) -> dict[str, Any] | None:
    outputs = history_entry.get("outputs", {})
    node_ids = [node_id] if (node_id and node_id in outputs) else list(outputs.keys())
    for nid in node_ids:
        node_out = outputs.get(nid, {})
        if not isinstance(node_out, dict):
            continue
        for val in node_out.values():
            if not isinstance(val, list):
                continue
            for item in val:
                if isinstance(item, dict) and "filename" in item:
                    fn = str(item["filename"])
                    if extensions is None or fn.lower().endswith(extensions):
                        return item
                elif isinstance(item, str):
                    if extensions is None or item.lower().endswith(extensions):
                        return {"filename": item, "subfolder": "", "type": "output"}
    return None


def _fetch_output_file(
    base_url: str,
    item: dict[str, Any] | None,
    dest_path: str,
    comfy_dir: str = DEFAULT_COMFY_DIR,
    fallback_glob: str | None = None,
    api_key: str | None = None,
) -> str:
    os.makedirs(os.path.dirname(os.path.abspath(dest_path)), exist_ok=True)
    if item is not None:
        filename = str(item["filename"])
        subfolder = str(item.get("subfolder") or "")
        ftype = str(item.get("type") or "output")
        qs = urllib.parse.urlencode({"filename": filename, "subfolder": subfolder, "type": ftype})
        prefix = _api_prefix(base_url)
        try:
            _status, raw = _http_request(
                f"{base_url.rstrip('/')}{prefix}/view?{qs}",
                headers=_auth_headers(base_url, api_key),
                timeout=90.0,
            )
            with open(dest_path, "wb") as fh:
                fh.write(raw)
            return dest_path
        except RuntimeError:
            if not is_cloud_url(base_url):
                local_cand = os.path.join(comfy_dir, ftype, subfolder, filename)
                if os.path.isfile(local_cand):
                    shutil.copy2(local_cand, dest_path)
                    return dest_path
                if os.path.isfile(filename):
                    shutil.copy2(filename, dest_path)
                    return dest_path
            raise

    if fallback_glob and not is_cloud_url(base_url):
        matches = sorted(glob.glob(fallback_glob), key=os.path.getmtime, reverse=True)
        if matches:
            shutil.copy2(matches[0], dest_path)
            return dest_path

    raise RuntimeError(f"ComfyUI output file not found for {dest_path}")


class GpuGuardError(RuntimeError):
    """Raised when a single-GPU VRAM guard refuses to launch a heavy ComfyUI job (e.g. resident Ollama model)."""


def list_ollama_running_models(ollama_url: str | None = None, *, timeout: float = 5.0) -> list[str]:
    """Return currently resident Ollama model names from `GET /api/ps` (`[]` if Ollama is offline)."""
    base = (ollama_url or os.environ.get("OLLAMA_URL") or "http://127.0.0.1:11434").rstrip("/")
    req = urllib.request.Request(f"{base}/api/ps", method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except (OSError, urllib.error.URLError, json.JSONDecodeError, ValueError):
        return []
    models = data.get("models") if isinstance(data, dict) else []
    if not isinstance(models, list):
        return []
    out: list[str] = []
    for item in models:
        if isinstance(item, dict) and item.get("name"):
            out.append(str(item["name"]))
    return out


def unload_ollama_models(
    ollama_url: str | None = None,
    models: list[str] | None = None,
    *,
    timeout: float = 10.0,
) -> list[str]:
    """Request Ollama to immediately evict resident models (`keep_alive: 0`) and return remaining loaded models."""
    base = (ollama_url or os.environ.get("OLLAMA_URL") or "http://127.0.0.1:11434").rstrip("/")
    targets = list(models) if models is not None else list_ollama_running_models(base, timeout=timeout)
    for model_name in targets:
        payload = json.dumps({"model": model_name, "prompt": "", "keep_alive": 0}).encode("utf-8")
        req = urllib.request.Request(
            f"{base}/api/generate",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout):
                pass
        except (OSError, urllib.error.URLError):
            continue
    return list_ollama_running_models(base, timeout=timeout)


def ensure_gpu_clear_for_edit(
    *,
    ollama_url: str | None = None,
    unload_ollama: bool = True,
    check_ollama: bool = True,
) -> dict[str, Any]:
    """Single-GPU safety guard (F9): ensure Ollama holds zero resident VRAM models before 3-ref Qwen-Image-Edit."""
    if not check_ollama:
        return {"ok": True, "checked": False, "unloaded": [], "resident_models": []}
    base = (ollama_url or os.environ.get("OLLAMA_URL") or "http://127.0.0.1:11434").rstrip("/")
    running = list_ollama_running_models(base)
    if not running:
        return {"ok": True, "checked": True, "unloaded": [], "resident_models": []}
    if not unload_ollama:
        raise GpuGuardError(
            f"Ollama holds resident VRAM model(s) {running} at {base}; refusing 3-ref Qwen-Image-Edit (15.5 GB peak) "
            "without --unload-ollama to prevent OOM."
        )
    remaining = unload_ollama_models(base, running)
    if remaining:
        raise GpuGuardError(
            f"Ollama still holds resident VRAM model(s) {remaining} at {base} after unload attempt; "
            "refusing 3-ref Qwen-Image-Edit to prevent OOM."
        )
    return {"ok": True, "checked": True, "unloaded": running, "resident_models": []}


def query_gpu_vram_mib() -> dict[str, int]:
    """Return RTX GPU VRAM stats (`used_mib`, `free_mib`, `total_mib`) from `nvidia-smi`."""
    try:
        out = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=memory.used,memory.free,memory.total", "--format=csv,noheader,nounits"],
            text=True,
            timeout=5.0,
        ).strip()
        first = out.splitlines()[0]
        used, free, total = [int(x.strip()) for x in first.split(",")[:3]]
        return {"used_mib": used, "free_mib": free, "total_mib": total}
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        return {"used_mib": 0, "free_mib": 0, "total_mib": 0}


def is_mw_sharing_lora_active(service: str = MW_SHARING_LORA_SERVICE) -> bool:
    """Return True when `mw-sharing-lora.service` (holding ~8.7 GB VRAM on :1936) is active."""
    try:
        proc = subprocess.run(
            ["systemctl", "--user", "is-active", "--quiet", service],
            check=False,
            timeout=5.0,
        )
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def set_mw_sharing_lora_active(active: bool, service: str = MW_SHARING_LORA_SERVICE) -> None:
    """Start or stop `mw-sharing-lora.service` (`LAB-RULES #4`: 0-VRAM `strix-llama` fallback when stopped)."""
    verb = "start" if active else "stop"
    subprocess.run(["systemctl", "--user", verb, service], check=False, timeout=15.0)
    if not active:
        time.sleep(1.5)


@contextlib.contextmanager
def gpu_exclusive_for_comfy(
    *,
    auto_yield: bool = True,
    min_free_mib: int = 13500,
    ollama_url: str | None = None,
    lock_path: str | Path = DEFAULT_GPU_LOCK_PATH,
    _is_lora_active: Callable[[], bool] | None = None,
    _set_lora_active: Callable[[bool], None] | None = None,
    _list_ollama: Callable[[], list[str]] | None = None,
    _unload_ollama: Callable[[list[str]], list[str]] | None = None,
    _query_vram: Callable[[], dict[str, int]] | None = None,
) -> Iterator[dict[str, Any]]:
    """Acquire exclusive single-GPU access for heavy 16 GB ComfyUI 3D jobs and ALWAYS restore `mw-sharing-lora`."""
    is_lora = _is_lora_active or is_mw_sharing_lora_active
    set_lora = _set_lora_active or set_mw_sharing_lora_active
    list_oll = _list_ollama or (lambda: list_ollama_running_models(ollama_url))
    unload_oll = _unload_ollama or (lambda mods: unload_ollama_models(ollama_url, mods))
    get_vram = _query_vram or query_gpu_vram_mib

    lp = Path(lock_path)
    lp.parent.mkdir(parents=True, exist_ok=True)
    lora_was_active = False
    lora_stopped = False
    unloaded_ollama: list[str] = []

    with lp.open("w", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            lora_was_active = bool(is_lora())
            running_ollama = list(list_oll())

            if not auto_yield and (lora_was_active or running_ollama):
                holders: list[str] = []
                if lora_was_active:
                    holders.append(MW_SHARING_LORA_SERVICE)
                if running_ollama:
                    holders.append(f"ollama:{','.join(running_ollama)}")
                raise GpuGuardError(
                    f"Single-GPU guard blocked launch (auto_yield=False): active VRAM holders {holders}. "
                    "Enable auto_yield or stop mw-sharing-lora.service before queueing 3D ComfyUI jobs."
                )

            if lora_was_active:
                set_lora(False)
                lora_stopped = True

            if running_ollama:
                remaining = list(unload_oll(running_ollama))
                if remaining:
                    raise GpuGuardError(
                        f"Ollama still holds resident model(s) {remaining} after unload; refusing 16 GB 3D job."
                    )
                unloaded_ollama = running_ollama

            vram = dict(get_vram())
            free_mib = int(vram.get("free_mib", 0))
            if free_mib < int(min_free_mib):
                raise GpuGuardError(
                    f"Single-GPU guard refused launch: only {free_mib} MiB free VRAM "
                    f"(need >= {min_free_mib} MiB for local 3D ComfyUI graph)."
                )

            yield {
                "ok": True,
                "lora_was_active": lora_was_active,
                "unloaded_ollama": unloaded_ollama,
                "used_mib": int(vram.get("used_mib", 0)),
                "free_mib": free_mib,
                "total_mib": int(vram.get("total_mib", 0)),
                "lock_path": str(lp),
            }
        finally:
            if lora_was_active and lora_stopped:
                with contextlib.suppress(Exception):
                    set_lora(True)
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def run_edit_workflow(
    base_url: str,
    greybox_png: str,
    ref_png: str | None,
    out_png: str,
    prompt: str,
    seed: int = 42,
    workflow_path: str = DEFAULT_EDIT_WORKFLOW,
    comfy_dir: str = DEFAULT_COMFY_DIR,
    graph_out_json: str | None = None,
    ref2_png: str | None = None,
    check_gpu_guard: bool = False,
    ollama_url: str | None = None,
    unload_ollama: bool = True,
) -> tuple[str, float]:
    """Run 01_edit.api.json (Qwen-Image-Edit 2511 + Lightning 4-step) and save concept PNG."""
    if check_gpu_guard or ref2_png is not None:
        ensure_gpu_clear_for_edit(ollama_url=ollama_url, unload_ollama=unload_ollama, check_ollama=True)
    if not os.path.isfile(workflow_path):
        raise ValueError(f"edit workflow not found: {workflow_path}")

    with open(workflow_path, encoding="utf-8") as fh:
        graph = copy.deepcopy(json.load(fh))

    t0 = time.time()
    grey_name = upload_image(base_url, greybox_png)
    graph["1"]["inputs"]["image"] = grey_name

    if ref_png:
        ref_name = upload_image(base_url, ref_png)
        graph["2"] = {
            "class_type": "LoadImage",
            "inputs": {"image": ref_name},
            "_meta": {"title": "Load: kit reference plate"},
        }
        graph["17"]["inputs"]["image2"] = ["2", 0]
        graph["18"]["inputs"]["image2"] = ["2", 0]

    if ref2_png:
        ref2_name = upload_image(base_url, ref2_png)
        graph["3"] = {
            "class_type": "LoadImage",
            "inputs": {"image": ref2_name},
            "_meta": {"title": "Load: secondary kit reference plate"},
        }
        graph["17"]["inputs"]["image3"] = ["3", 0]
        graph["18"]["inputs"]["image3"] = ["3", 0]

    graph["17"]["inputs"]["prompt"] = prompt
    graph["22"]["inputs"]["seed"] = int(seed)
    tag = uuid.uuid4().hex[:8]
    graph["28"]["inputs"]["filename_prefix"] = f"kb_edit_{tag}"

    if graph_out_json:
        with open(graph_out_json, "w", encoding="utf-8") as fh:
            json.dump(graph, fh, indent=2)

    entry = queue_and_wait(base_url, graph, timeout=600.0)
    item = _extract_output_item(entry, node_id="28", extensions=(".png", ".jpg", ".webp"))
    _fetch_output_file(
        base_url,
        item,
        out_png,
        comfy_dir=comfy_dir,
        fallback_glob=os.path.join(comfy_dir, "output", f"kb_edit_{tag}*.png"),
    )
    return os.path.abspath(out_png), time.time() - t0
