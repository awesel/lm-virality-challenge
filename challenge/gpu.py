"""On-demand NVIDIA L4 GPU worker execution, HMAC auth, quota tracking, and HTTP API."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import shutil
import signal
import subprocess
import tarfile
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import modal

from challenge.config import (
    INSTANCES,
    MAX_GPU_SECONDS_PER_DAY,
    START_AT_PT,
    gpu_io_vol,
    gpu_usage_dict,
    utc_day_str,
    write_json,
)

JOB_ID_RE = re.compile(r"^[a-z0-9]+_[0-9]+_[a-f0-9]+$")


def make_gpu_job_token(inst_key: str, secret_key: str) -> str:
    sig = hmac.new(secret_key.encode("utf-8"), inst_key.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{inst_key}:{sig}"


def verify_gpu_job_token(token: Optional[str], secret_key: str) -> Optional[str]:
    if not token or ":" not in token or not secret_key:
        return None
    inst_key, sig = token.split(":", 1)
    if inst_key not in INSTANCES:
        return None
    expected = hmac.new(secret_key.encode("utf-8"), inst_key.encode("utf-8"), hashlib.sha256).hexdigest()
    return inst_key if hmac.compare_digest(sig, expected) else None


def get_gpu_usage_seconds(inst_key: str, utc_day: Optional[str] = None) -> float:
    try:
        val = gpu_usage_dict.get(f"{inst_key}:{utc_day or utc_day_str()}")
        return float(val) if val is not None else 0.0
    except Exception:
        return 0.0


def add_gpu_usage_seconds(inst_key: str, delta_seconds: float, utc_day: Optional[str] = None) -> float:
    key = f"{inst_key}:{utc_day or utc_day_str()}"
    new_val = round(get_gpu_usage_seconds(inst_key, utc_day) + max(0.0, float(delta_seconds)), 2)
    try:
        gpu_usage_dict[key] = new_val
    except Exception:
        pass
    return new_val


def sum_gpu_usage_seconds(inst_key: str, now_utc: datetime) -> Tuple[float, float]:
    """Return (today_utc_seconds, cumulative_seconds) for inst_key."""
    today_s = get_gpu_usage_seconds(inst_key, utc_day_str(now_utc))
    cur = (START_AT_PT.astimezone(timezone.utc) - timedelta(days=1)).date()
    end = now_utc.date()
    cum_s = 0.0
    while cur <= end:
        cum_s += get_gpu_usage_seconds(inst_key, cur.strftime("%Y-%m-%d"))
        cur += timedelta(days=1)
    return round(today_s, 2), round(cum_s, 2)


def _safe_tail(text: str, max_chars: int = 131072) -> str:
    if len(text) <= max_chars:
        return text
    return f"... [truncated {len(text) - max_chars} chars] ...\n" + text[-max_chars:]


def _reap_process_group(proc: Optional[subprocess.Popen]) -> None:
    if proc is None:
        return
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        pass
    try:
        proc.wait(timeout=10)
    except Exception:
        pass
    for stream in (proc.stdout, proc.stderr):
        if stream is not None:
            try:
                stream.close()
            except Exception:
                pass


def execute_gpu_job(job_id: str, inst_key: str, cmd: str, out_subdir: str = "out") -> Dict[str, Any]:
    """Execute a command in an isolated per-job dir on an NVIDIA L4 GPU and pack outputs."""
    gpu_io_vol.reload()
    job_dir = Path(f"/gpu-io/{job_id}")
    status_path = job_dir / "status.json"
    in_tar = job_dir / "in.tar.gz"
    out_tar = job_dir / "out.tar.gz"
    work_dir = Path(f"/tmp/job_{job_id}")
    utc_day = utc_day_str()

    created_at: Optional[str] = None
    if status_path.exists():
        try:
            existing = json.loads(status_path.read_text(encoding="utf-8"))
            created_at = existing.get("created_at")
            if existing.get("status") == "cancelled":
                return existing
        except Exception:
            pass

    started_at = datetime.now(timezone.utc).isoformat()
    running_status: Dict[str, Any] = {
        "job_id": job_id,
        "instance": inst_key,
        "status": "running",
        "cmd": cmd,
        "out_subdir": out_subdir,
        "started_at": started_at,
    }
    if created_at:
        running_status["created_at"] = created_at
    write_json(status_path, running_status)
    gpu_io_vol.commit()

    t0 = time.monotonic()
    exit_code = 1
    timed_out = False
    stdout = ""
    stderr = ""
    has_output = False
    output_bytes = 0
    proc: Optional[subprocess.Popen] = None

    try:
        if work_dir.exists():
            shutil.rmtree(work_dir, ignore_errors=True)
        work_dir.mkdir(parents=True, exist_ok=True)
        if not in_tar.exists():
            raise FileNotFoundError(f"Missing input archive: {in_tar}")

        with tarfile.open(in_tar, mode="r:gz") as tf:
            tf.extractall(path=work_dir, filter="data")

        out_dir = (work_dir / (out_subdir or "out")).resolve()
        work_root = work_dir.resolve()
        if out_dir != work_root and work_root not in out_dir.parents:
            raise ValueError(f"Invalid out_subdir outside job directory: {out_subdir!r}")
        out_dir.mkdir(parents=True, exist_ok=True)

        proc = subprocess.Popen(
            ["bash", "-lc", cmd],
            cwd=str(work_dir),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        try:
            out_s, err_s = proc.communicate(timeout=840)
            exit_code = int(proc.returncode if proc.returncode is not None else 1)
            stdout = out_s or ""
            stderr = err_s or ""
        except subprocess.TimeoutExpired:
            timed_out = True
            exit_code = 124
            _reap_process_group(proc)
            try:
                out_s, err_s = proc.communicate(timeout=5)
                stdout = out_s or ""
                stderr = err_s or ""
            except Exception:
                pass
            stderr = (stderr + "\n[run_gpu_job] Command timed out after 840s.").strip()
        finally:
            _reap_process_group(proc)
            proc = None

        if out_dir.is_dir():
            entries = sorted(out_dir.iterdir())
            if entries:
                tmp_tar = job_dir / "out.tar.gz.tmp"
                with tarfile.open(tmp_tar, mode="w:gz") as tf:
                    for item in entries:
                        tf.add(item, arcname=item.name)
                tmp_tar.replace(out_tar)
                output_bytes = out_tar.stat().st_size
                has_output = True

    except Exception as exc:
        stderr = (stderr + f"\n[run_gpu_job] Worker error: {exc}").strip()
        exit_code = 1

    finally:
        _reap_process_group(proc)
        elapsed = round(time.monotonic() - t0, 2)
        used_today = add_gpu_usage_seconds(inst_key, elapsed, utc_day)
        rem_today = round(max(0.0, MAX_GPU_SECONDS_PER_DAY - used_today), 2)
        final_status: Dict[str, Any] = {
            "job_id": job_id,
            "instance": inst_key,
            "status": "completed" if exit_code == 0 else "failed",
            "exit_code": exit_code,
            "timed_out": timed_out,
            "cmd": cmd,
            "out_subdir": out_subdir,
            "started_at": started_at,
            "finished_at": datetime.now(timezone.utc).isoformat(),
            "gpu_seconds": elapsed,
            "usage_today_seconds": used_today,
            "remaining_today_seconds": rem_today,
            "has_output": has_output,
            "output_bytes": output_bytes,
            "stdout": _safe_tail(stdout),
            "stderr": _safe_tail(stderr),
        }
        if created_at:
            final_status["created_at"] = created_at
        try:
            write_json(status_path, final_status)
            gpu_io_vol.commit()
        except Exception:
            pass
        shutil.rmtree(work_dir, ignore_errors=True)

    return final_status


def build_gpu_api(spawn_job_fn: Callable[[str, str, str, str], Any]):
    """Build the FastAPI ASGI app backing /usr/local/bin/gpu-render."""
    from fastapi import FastAPI, File, Form, Header, HTTPException, UploadFile
    from fastapi.responses import FileResponse

    # Expose UploadFile in module globals so `from __future__ import annotations`
    # does not leave a ForwardRef('UploadFile') unresolved in Pydantic v2.
    globals()["UploadFile"] = UploadFile

    web = FastAPI(title="LM Virality v2 GPU Worker API")

    def _auth(x_gpu_token: Optional[str]) -> str:
        inst_key = verify_gpu_job_token(x_gpu_token, os.environ.get("GPU_WORKER_TOKEN", ""))
        if not inst_key:
            raise HTTPException(status_code=401, detail="Invalid or missing X-GPU-Token")
        return inst_key

    def _job_dir(job_id: str, inst_key: str) -> Path:
        if not JOB_ID_RE.match(job_id) or not job_id.startswith(f"{inst_key}_"):
            raise HTTPException(status_code=404, detail="Job not found")
        return Path(f"/gpu-io/{job_id}")

    @web.get("/quota")
    def get_quota(x_gpu_token: Optional[str] = Header(default=None, alias="X-GPU-Token")):
        inst_key = _auth(x_gpu_token)
        utc_day = utc_day_str()
        used_s = get_gpu_usage_seconds(inst_key, utc_day)
        rem_s = max(0.0, MAX_GPU_SECONDS_PER_DAY - used_s)
        return {
            "instance": inst_key,
            "utc_day": utc_day,
            "used_seconds": round(used_s, 2),
            "used_minutes": round(used_s / 60.0, 2),
            "limit_seconds": MAX_GPU_SECONDS_PER_DAY,
            "limit_minutes": round(MAX_GPU_SECONDS_PER_DAY / 60.0, 2),
            "remaining_seconds": round(rem_s, 2),
            "remaining_minutes": round(rem_s / 60.0, 2),
        }

    @web.get("/jobs")
    def list_jobs(x_gpu_token: Optional[str] = Header(default=None, alias="X-GPU-Token")):
        inst_key = _auth(x_gpu_token)
        gpu_io_vol.reload()
        root = Path("/gpu-io")
        prefix = f"{inst_key}_"
        items: List[Tuple[str, Dict[str, Any]]] = []
        if root.is_dir():
            for entry in root.iterdir():
                if not entry.is_dir() or not entry.name.startswith(prefix):
                    continue
                st_path = entry / "status.json"
                if not st_path.exists():
                    continue
                try:
                    st = json.loads(st_path.read_text(encoding="utf-8"))
                except Exception:
                    continue
                sort_key = str(st.get("created_at") or st.get("started_at") or entry.name)
                items.append(
                    (
                        sort_key,
                        {
                            "job_id": st.get("job_id", entry.name),
                            "status": st.get("status", "unknown"),
                            "exit_code": st.get("exit_code"),
                            "gpu_seconds": st.get("gpu_seconds"),
                            "created_at": st.get("created_at"),
                            "started_at": st.get("started_at"),
                            "finished_at": st.get("finished_at"),
                            "has_output": bool(st.get("has_output")),
                            "cmd": str(st.get("cmd") or "")[:120],
                        },
                    )
                )
        items.sort(key=lambda pair: pair[0], reverse=True)
        return {"instance": inst_key, "jobs": [rec for _, rec in items[:25]]}

    @web.post("/jobs")
    async def submit_job(
        file: UploadFile = File(...),
        cmd: str = Form(...),
        out_subdir: str = Form("out"),
        x_gpu_token: Optional[str] = Header(default=None, alias="X-GPU-Token"),
    ):
        inst_key = _auth(x_gpu_token)
        utc_day = utc_day_str()
        used_s = get_gpu_usage_seconds(inst_key, utc_day)
        rem_s = max(0.0, MAX_GPU_SECONDS_PER_DAY - used_s)
        if used_s >= MAX_GPU_SECONDS_PER_DAY:
            raise HTTPException(
                status_code=429,
                detail={
                    "error": "Daily L4 GPU quota exceeded (240 min/day)",
                    "utc_day": utc_day,
                    "used_minutes": round(used_s / 60.0, 2),
                    "limit_minutes": round(MAX_GPU_SECONDS_PER_DAY / 60.0, 2),
                },
            )

        clean_sub = (out_subdir or "out").strip()
        if clean_sub.startswith("/") or ".." in Path(clean_sub).parts:
            raise HTTPException(status_code=400, detail=f"Invalid out_subdir: {out_subdir!r}")

        job_id = f"{inst_key}_{int(time.time())}_{uuid.uuid4().hex[:8]}"
        job_dir = Path(f"/gpu-io/{job_id}")
        job_dir.mkdir(parents=True, exist_ok=True)
        with (job_dir / "in.tar.gz").open("wb") as f:
            while chunk := await file.read(512 * 1024):
                f.write(chunk)

        write_json(
            job_dir / "status.json",
            {
                "job_id": job_id,
                "instance": inst_key,
                "status": "queued",
                "cmd": cmd,
                "out_subdir": clean_sub,
                "created_at": datetime.now(timezone.utc).isoformat(),
            },
        )
        gpu_io_vol.commit()
        call = spawn_job_fn(job_id, inst_key, cmd, clean_sub)
        try:
            if getattr(call, "object_id", None):
                (job_dir / "call_id.txt").write_text(str(call.object_id), encoding="utf-8")
                gpu_io_vol.commit()
        except Exception:
            pass

        return {
            "job_id": job_id,
            "status": "queued",
            "used_seconds": round(used_s, 2),
            "remaining_seconds": round(rem_s, 2),
            "remaining_minutes": round(rem_s / 60.0, 2),
        }

    @web.get("/jobs/{job_id}")
    def get_job_status(job_id: str, x_gpu_token: Optional[str] = Header(default=None, alias="X-GPU-Token")):
        inst_key = _auth(x_gpu_token)
        job_dir = _job_dir(job_id, inst_key)
        gpu_io_vol.reload()
        st_path = job_dir / "status.json"
        if not st_path.exists():
            raise HTTPException(status_code=404, detail="Job status not found")
        return json.loads(st_path.read_text(encoding="utf-8"))

    @web.post("/jobs/{job_id}/cancel")
    def cancel_job(job_id: str, x_gpu_token: Optional[str] = Header(default=None, alias="X-GPU-Token")):
        inst_key = _auth(x_gpu_token)
        job_dir = _job_dir(job_id, inst_key)
        gpu_io_vol.reload()
        st_path = job_dir / "status.json"
        if not st_path.exists():
            raise HTTPException(status_code=404, detail="Job status not found")
        st = json.loads(st_path.read_text(encoding="utf-8"))
        if st.get("status") in ("completed", "failed", "cancelled"):
            return st

        call_id_path = job_dir / "call_id.txt"
        if call_id_path.exists():
            call_id = call_id_path.read_text(encoding="utf-8").strip()
            if call_id:
                try:
                    modal.FunctionCall.from_id(call_id).cancel(terminate_containers=True)
                except Exception:
                    pass

        now_iso = datetime.now(timezone.utc).isoformat()
        st["status"] = "cancelled"
        st["exit_code"] = 130
        st["cancelled_at"] = now_iso
        st.setdefault("finished_at", now_iso)
        write_json(st_path, st)
        gpu_io_vol.commit()
        return st

    @web.get("/jobs/{job_id}/output")
    def get_job_output(job_id: str, x_gpu_token: Optional[str] = Header(default=None, alias="X-GPU-Token")):
        inst_key = _auth(x_gpu_token)
        job_dir = _job_dir(job_id, inst_key)
        gpu_io_vol.reload()
        out_path = job_dir / "out.tar.gz"
        if not out_path.exists():
            raise HTTPException(status_code=404, detail="Job output not found")
        return FileResponse(path=str(out_path), media_type="application/gzip", filename=f"{job_id}_out.tar.gz")

    return web
