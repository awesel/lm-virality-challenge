"""Modal deployment entrypoint for the Language Model Virality Challenge (`lm-virality-v2`).

Deploy:
  modal deploy app.py
"""

from __future__ import annotations

import json
from typing import Any, Dict

import modal

from challenge.config import (
    APP_NAME,
    SANDBOX_TIMEOUT_S,
    app,
    app_secret,
    codex_auth_vol,
    gpu_io_vol,
    state_vol,
)
from challenge.digest import run_daily_health_digest
from challenge.gpu import build_gpu_api, execute_gpu_job
from challenge.images import GPU_API_IMAGE, GPU_WORKER_IMAGE, ORCHESTRATOR_IMAGE
from challenge.metrics import build_anonymized_public_metrics, snapshot_all_channels_metrics
from challenge.runner import execute_instance_turn, run_launch_turn_zero, run_scheduler_tick


@app.function(
    image=GPU_WORKER_IMAGE,
    gpu="L4",
    cpu=(2.0, 6.0),
    memory=(4096, 24576),
    volumes={"/gpu-io": gpu_io_vol},
    timeout=900,
    max_containers=6,
)
def run_gpu_job(job_id: str, inst_key: str, cmd: str, out_subdir: str = "out") -> Dict[str, Any]:
    return execute_gpu_job(job_id, inst_key, cmd, out_subdir)


@app.function(
    image=GPU_API_IMAGE,
    secrets=[app_secret],
    volumes={"/gpu-io": gpu_io_vol},
    timeout=300,
)
@modal.asgi_app()
def gpu_api():
    return build_gpu_api(run_gpu_job.spawn)


@app.function(
    image=ORCHESTRATOR_IMAGE,
    secrets=[app_secret],
    volumes={"/state": state_vol},
    timeout=SANDBOX_TIMEOUT_S + 600,
    retries=0,
)
def run_instance_turn(instance_key: str, turn: int, force: bool = False) -> Dict[str, Any]:
    return execute_instance_turn(instance_key, turn, force=force, gpu_api_fn=gpu_api)


@app.function(
    image=GPU_API_IMAGE,
    volumes={"/state": state_vol},
    timeout=60,
)
@modal.asgi_app()
def public_metrics():
    """Read-only anonymized hourly metrics feed for live charts."""
    from fastapi import FastAPI
    from fastapi.responses import JSONResponse

    api = FastAPI()

    @api.get("/")
    def get_metrics():
        state_vol.reload()
        return JSONResponse(
            content=build_anonymized_public_metrics(),
            headers={"Cache-Control": "public, max-age=1800"},
        )

    return api


@app.function(
    image=ORCHESTRATOR_IMAGE,
    secrets=[app_secret],
    volumes={"/state": state_vol},
    timeout=180,
)
def collect_metrics_now() -> Dict[str, Any]:
    return snapshot_all_channels_metrics()


@app.function(
    image=ORCHESTRATOR_IMAGE,
    secrets=[app_secret],
    volumes={"/state": state_vol},
    schedule=modal.Cron("*/10 * * * *", timezone="America/Los_Angeles"),
    timeout=300,
)
def scheduler_tick() -> Dict[str, Any]:
    return run_scheduler_tick(run_instance_turn.spawn)


@app.function(
    image=ORCHESTRATOR_IMAGE,
    secrets=[app_secret],
    volumes={"/state": state_vol, "/codex-auth": codex_auth_vol},
    schedule=modal.Cron("0 9 * * *", timezone="America/Los_Angeles"),
    timeout=300,
)
def daily_health_digest() -> Dict[str, Any]:
    return run_daily_health_digest()


@app.function(
    image=ORCHESTRATOR_IMAGE,
    secrets=[app_secret],
    volumes={"/state": state_vol, "/codex-auth": codex_auth_vol},
    timeout=300,
)
def send_daily_digest_now() -> Dict[str, Any]:
    return run_daily_health_digest()


@app.function(
    image=ORCHESTRATOR_IMAGE,
    secrets=[app_secret],
    volumes={"/state": state_vol},
    timeout=120,
)
def launch_turn_zero(force: bool = False) -> Dict[str, Any]:
    return run_launch_turn_zero(run_instance_turn.spawn, force=force)


@app.local_entrypoint()
def launch(force: bool = False) -> None:
    """Trigger Turn 0 on the deployed Modal app."""
    res = modal.Function.from_name(APP_NAME, "launch_turn_zero").remote(force=force)
    print(json.dumps(res, indent=2))
