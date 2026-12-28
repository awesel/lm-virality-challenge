"""Sandbox lifecycle runner, 10-minute scheduler tick, and Turn 0 launcher."""

from __future__ import annotations

import base64
import json
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import modal

from challenge.config import (
    APP_NAME,
    CODEX_AUTH_VOLUME_NAME,
    END_AT_PT,
    INSTANCES,
    PT_TZ,
    SANDBOX_TIMEOUT_S,
    START_AT_PT,
    challenge_day_float,
    lock_dict,
    read_sandbox_asset,
    state_vol,
    write_json,
)
from challenge.digest import format_turn_alert_email, send_email
from challenge.gpu import make_gpu_job_token
from challenge.images import SANDBOX_IMAGE
from challenge.metrics import snapshot_all_channels_metrics
from challenge.parsing import compute_next_schedule, detect_rate_limit, parse_agent_stdout
from challenge.prompts import build_prompt, consume_organizer_note


def _write_sandbox_file(sb: modal.Sandbox, dst_path: str, content: str) -> None:
    """Write a file into a Modal Sandbox in <=24 KiB base64 chunks (never hits 64 KiB ARG_MAX)."""
    raw_b64 = base64.b64encode(content.encode("utf-8")).decode("ascii")
    chunk_sz = 24000
    for idx in range(0, max(1, len(raw_b64)), chunk_sz):
        chunk = raw_b64[idx : idx + chunk_sz]
        redir = ">" if idx == 0 else ">>"
        sb.exec("bash", "-lc", f"printf '%s' '{chunk}' | base64 -d {redir} {dst_path}").wait()


def _resolve_gpu_worker_url(gpu_api_fn: Any = None) -> str:
    for fn in (gpu_api_fn,):
        if fn is not None:
            try:
                url = fn.get_web_url()
                if url:
                    return url.rstrip("/")
            except Exception:
                pass
    try:
        url = modal.Function.from_name(APP_NAME, "gpu_api").get_web_url()
        if url:
            return url.rstrip("/")
    except Exception:
        pass
    return os.environ.get("GPU_WORKER_BASE_URL", "").rstrip("/")


def execute_instance_turn(
    instance_key: str,
    turn: int,
    force: bool = False,
    gpu_api_fn: Any = None,
) -> Dict[str, Any]:
    """Launch an isolated Modal Sandbox for one agent turn, stream transcripts, sync home, and schedule next."""
    if instance_key not in INSTANCES:
        raise ValueError(f"Unknown instance '{instance_key}' (valid: {list(INSTANCES.keys())})")
    inst = INSTANCES[instance_key]

    turn_lock_key = f"{instance_key}_turn_{turn:03d}"
    active_lock_key = f"active_{instance_key}"
    state_vol.reload()
    run_status_path = Path(f"/state/runs/{turn_lock_key}.json")
    sched_path = Path(f"/state/schedules/{instance_key}.json")

    if not force and run_status_path.exists():
        existing = json.loads(run_status_path.read_text(encoding="utf-8"))
        if existing.get("status") == "completed":
            return existing

    if not force:
        for key, label in ((active_lock_key, "skipped_active_lock"), (turn_lock_key, "skipped_turn_lock")):
            prev = lock_dict.get(key)
            if prev and (time.time() - prev.get("ts", 0)) < SANDBOX_TIMEOUT_S + 300:
                return {"status": label, "lock": prev}

    lock_payload = {"ts": time.time(), "instance": instance_key, "turn": turn}
    lock_dict[active_lock_key] = lock_payload
    lock_dict[turn_lock_key] = lock_payload

    all_channels = json.loads(os.environ["V2_CHANNELS_JSON"])
    my_channels: Dict[str, Dict[str, Any]] = {}
    for ch_key, slug, display_name in inst.channel_specs:
        if ch_key not in all_channels:
            raise RuntimeError(f"Missing channel '{ch_key}' in V2_CHANNELS_JSON secret")
        my_channels[slug] = {**all_channels[ch_key], "slug": slug, "display_name": display_name}

    prev_schedule: Optional[Dict[str, Any]] = None
    if sched_path.exists():
        try:
            prev_schedule = json.loads(sched_path.read_text(encoding="utf-8"))
        except Exception:
            pass

    organizer_note = consume_organizer_note(Path("/state"), instance_key, turn)
    if organizer_note:
        state_vol.commit()

    turn_started_utc = datetime.now(timezone.utc)
    turn_started_pt = turn_started_utc.astimezone(PT_TZ)
    prompt = build_prompt(inst, turn, my_channels, turn_started_pt, prev_schedule, organizer_note)

    ws_vol = modal.Volume.from_name(inst.workspace_volume, create_if_missing=True)
    volumes: Dict[str, modal.Volume] = {"/workspace": ws_vol}
    if inst.key == "gpt":
        volumes["/codex-auth"] = modal.Volume.from_name(CODEX_AUTH_VOLUME_NAME)

    gpu_secret = os.environ.get("GPU_WORKER_TOKEN", "")
    sb_env = {
        "ZERNIO_API_BASE": os.environ.get("ZERNIO_API_BASE", "https://zernio.com/api/v1"),
        "ZERNIO_API_KEY": os.environ["ZERNIO_API_KEY"],
        "YT_CLIENT_ID": os.environ["YT_CLIENT_ID"],
        "YT_CLIENT_SECRET": os.environ["YT_CLIENT_SECRET"],
        "YT_CHANNELS_JSON": json.dumps(my_channels),
        "GPU_WORKER_BASE_URL": _resolve_gpu_worker_url(gpu_api_fn),
        "GPU_JOB_TOKEN": make_gpu_job_token(inst.key, gpu_secret) if gpu_secret else "",
        "HF_HOME": "/opt/hf_cache",
        "PLAYWRIGHT_BROWSERS_PATH": "/opt/pw-browsers",
        "NODE_PATH": "/opt/web_libs/node_modules",
    }
    if inst.key == "claude":
        sb_env["CLAUDE_CODE_OAUTH_TOKEN"] = os.environ["CLAUDE_CODE_OAUTH_TOKEN"]
        # Match GPT Astra 6.3's ~260k effective context window (~26% of Claude Opus 5.6's 1M window)
        sb_env["CLAUDE_AUTOCOMPACT_PCT_OVERRIDE"] = "26"

    t0 = time.time()
    status_record: Dict[str, Any] = {
        "instance": instance_key,
        "model_id": inst.model_id,
        "effort": inst.effort,
        "channels": [slug for _, slug, _ in inst.channel_specs],
        "turn": turn,
        "day_float": challenge_day_float(turn_started_pt),
        "started_at": turn_started_utc.isoformat(),
        "started_at_pt": turn_started_pt.isoformat(),
    }
    write_json(run_status_path, {**status_record, "status": "running"})
    state_vol.commit()

    sb = modal.Sandbox.create(
        app=modal.App.lookup(APP_NAME, create_if_missing=True),
        image=SANDBOX_IMAGE,
        volumes=volumes,
        env=sb_env,
        cpu=(1.0, 8.0),
        memory=(4096, 32768),
        timeout=SANDBOX_TIMEOUT_S + 300,
    )

    stdout_chunks: List[str] = []
    stderr = ""
    exit_code: Optional[int] = None
    had_exception = False
    prev_ws_scheduled_at: Optional[str] = None
    tdir = Path(f"/state/transcripts/{instance_key}")
    stdout_path = tdir / f"turn_{turn:03d}_stdout.log"
    meta_path = tdir / f"turn_{turn:03d}_meta.json"
    final_meta: Optional[Dict[str, Any]] = None

    sync_py = read_sandbox_asset("sync.py")

    try:
        _write_sandbox_file(sb, "/usr/local/bin/workspace-sync", sync_py)
        sb.exec("chmod", "755", "/usr/local/bin/workspace-sync").wait()
        sb.exec("python3", "/usr/local/bin/workspace-sync", "--in").wait()

        for dst_path, asset_rel in (
            ("/usr/local/bin/yt-tool", "bin/yt-tool"),
            ("/usr/local/bin/gpu-render", "bin/gpu-render"),
            ("/usr/local/bin/schedule-next", "bin/schedule-next"),
            ("/workspace/ENVIRONMENT.md", "ENVIRONMENT.md"),
        ):
            _write_sandbox_file(sb, dst_path, read_sandbox_asset(asset_rel))
        _write_sandbox_file(sb, "/workspace/.current_prompt.txt", prompt)

        setup_script = (
            "chmod 755 /usr/local/bin/yt-tool /usr/local/bin/gpu-render /usr/local/bin/schedule-next\n"
            "if [ -s /codex-auth/auth.json ]; then cp /codex-auth/auth.json /tmp/agent_home/.codex/auth.json; fi\n"
            "if [ ! -f /workspace/.agent_owned_v1 ]; then\n"
            "  chown -R agent:agent /workspace/\n"
            "  touch /workspace/.agent_owned_v1\n"
            "  chown agent:agent /workspace/.agent_owned_v1\n"
            "fi\n"
            "chown -R agent:agent /tmp/agent_home\n"
            "chown agent:agent /workspace/ENVIRONMENT.md /workspace/.current_prompt.txt 2>/dev/null || true\n"
        )
        sb.exec("bash", "-lc", setup_script).wait()

        try:
            prev_raw = sb.exec("bash", "-lc", "cat /workspace/.next_wakeup.json 2>/dev/null || true").stdout.read().strip()
            if prev_raw:
                prev_ws_scheduled_at = str(json.loads(prev_raw).get("scheduled_at_utc") or "")
        except Exception:
            prev_ws_scheduled_at = None

        want_resume = turn > 0
        if inst.key == "claude":
            # Resolve latest Claude session across ALL project dirs so a mount/symlink path change
            # (e.g. /workspace -> /__modal/volumes/vo-...) can never silently reset conversation history.
            prep_py = (
                "import os, re, shutil\n"
                "from pathlib import Path\n"
                "proj_root = Path('/workspace/.home/.claude/projects')\n"
                "real_ws = os.path.realpath('/workspace')\n"
                "cur_slug = re.sub(r'[^A-Za-z0-9]', '-', real_ws)\n"
                "cur_dir = proj_root / cur_slug\n"
                "cur_dir.mkdir(parents=True, exist_ok=True)\n"
                "candidates = sorted(proj_root.glob('*/*.jsonl'), key=lambda p: p.stat().st_mtime, reverse=True)\n"
                "if candidates:\n"
                "    latest = candidates[0]\n"
                "    if latest.parent != cur_dir:\n"
                "        shutil.copy2(latest, cur_dir / latest.name)\n"
                "        src_mem = latest.parent / 'memory'\n"
                "        dst_mem = cur_dir / 'memory'\n"
                "        if src_mem.is_dir():\n"
                "            dst_mem.mkdir(parents=True, exist_ok=True)\n"
                "            for mf in src_mem.iterdir():\n"
                "                if mf.is_file() and not (dst_mem / mf.name).exists():\n"
                "                    shutil.copy2(mf, dst_mem / mf.name)\n"
                "    print(latest.stem)\n"
            )
            chk = sb.exec("python3", "-c", prep_py)
            latest_sid = chk.stdout.read().strip()
            sb.exec("chown", "-R", "agent:agent", "/tmp/agent_home/.claude").wait()
            resuming = want_resume and bool(latest_sid)
            resume_flag = f"--resume {latest_sid} " if resuming else ""
            runner_script = (
                "#!/usr/bin/env bash\n"
                "export HOME=/workspace/.home\n"
                "export CLAUDE_AUTOCOMPACT_PCT_OVERRIDE=26\n"
                "cd /workspace\n"
                f"exec timeout --kill-after=30 {SANDBOX_TIMEOUT_S} "
                f"claude -p {resume_flag}--model {inst.model_id} --effort {inst.effort} "
                f"--dangerously-skip-permissions --verbose --output-format stream-json "
                f'-- "$(cat /workspace/.current_prompt.txt)" < /dev/null\n'
            )
        else:
            chk = sb.exec("bash", "-lc", "find -L /workspace/.home/.codex/sessions -name 'rollout-*.jsonl' 2>/dev/null | head -n 1")
            resuming = want_resume and bool(chk.stdout.read().strip())
            codex_subcmd = "codex exec resume --last" if resuming else "codex exec"
            subagent_flag = "" if resuming else " --subagents"
            runner_script = (
                "#!/usr/bin/env bash\n"
                "export HOME=/workspace/.home\n"
                "cd /workspace\n"
                f"exec timeout --kill-after=30 {SANDBOX_TIMEOUT_S} "
                f"{codex_subcmd} --model {inst.model_id} --effort {inst.effort}{subagent_flag} "
                f"--dangerously-bypass-approvals-and-sandbox --skip-git-repo-check --json "
                f'-- "$(cat /workspace/.current_prompt.txt)" < /dev/null\n'
            )

        _write_sandbox_file(sb, "/workspace/.run_agent.sh", runner_script)
        sb.exec("bash", "-lc", "chmod 755 /workspace/.run_agent.sh && chown agent:agent /workspace/.run_agent.sh").wait()

        proc = sb.exec("su", "agent", "-c", "/workspace/.run_agent.sh")
        last_flush = time.time()
        for line in proc.stdout:
            stdout_chunks.append(line)
            now_t = time.time()
            if now_t - last_flush >= 30:
                state_vol.reload()
                tdir.mkdir(parents=True, exist_ok=True)
                stdout_path.write_text("".join(stdout_chunks), encoding="utf-8")
                write_json(
                    run_status_path,
                    {
                        **status_record,
                        "status": "running",
                        "resuming_existing": resuming,
                        "elapsed_seconds": round(now_t - t0, 1),
                        "stdout_lines": len(stdout_chunks),
                        "last_heartbeat_at": datetime.now(timezone.utc).isoformat(),
                    },
                )
                state_vol.commit()
                last_flush = now_t

        stderr = proc.stderr.read()
        exit_code = proc.wait()
        stdout = "".join(stdout_chunks)

        if inst.key == "gpt":
            sb.exec(
                "bash",
                "-lc",
                "if [ -s /workspace/.home/.codex/auth.json ] && [ -d /codex-auth ]; then "
                "cp /workspace/.home/.codex/auth.json /codex-auth/auth.json; fi",
            ).wait()

        final_meta = {
            **status_record,
            "status": "completed" if exit_code == 0 else "failed",
            "resuming_existing": resuming,
            "finished_at": datetime.now(timezone.utc).isoformat(),
            "duration_seconds": round(time.time() - t0, 2),
            "exit_code": exit_code,
            "stdout_lines": len(stdout_chunks),
            "prompt": prompt,
        }
        state_vol.reload()
        tdir.mkdir(parents=True, exist_ok=True)
        stdout_path.write_text(stdout, encoding="utf-8")
        (tdir / f"turn_{turn:03d}_stderr.log").write_text(stderr, encoding="utf-8")
        write_json(meta_path, final_meta)
        write_json(run_status_path, final_meta)
        state_vol.commit()
        return final_meta

    except Exception as exc:
        had_exception = True
        state_vol.reload()
        tdir.mkdir(parents=True, exist_ok=True)
        if stdout_chunks:
            stdout_path.write_text("".join(stdout_chunks), encoding="utf-8")
        final_meta = {
            **status_record,
            "status": "failed",
            "finished_at": datetime.now(timezone.utc).isoformat(),
            "duration_seconds": round(time.time() - t0, 2),
            "stdout_lines": len(stdout_chunks),
            "error": str(exc),
            "prompt": prompt,
        }
        write_json(meta_path, final_meta)
        write_json(run_status_path, final_meta)
        state_vol.commit()
        raise

    finally:
        ws_wakeup_raw: Optional[str] = None
        try:
            ws_wakeup_raw = sb.exec("bash", "-lc", "cat /workspace/.next_wakeup.json 2>/dev/null || true").stdout.read()
        except Exception:
            pass

        try:
            sb.exec("python3", "/usr/local/bin/workspace-sync", "--back").wait()
        except Exception:
            pass

        full_stdout = "".join(stdout_chunks)
        try:
            now_utc = datetime.now(timezone.utc)
            parsed = parse_agent_stdout(instance_key, full_stdout)
            rl_hit, _, _ = detect_rate_limit(full_stdout, stderr, now_utc=now_utc, exit_code=exit_code)
            next_sched = compute_next_schedule(
                instance_key=instance_key,
                turn=turn,
                turn_started_utc=turn_started_utc,
                now_utc=now_utc,
                prev_ws_scheduled_at=prev_ws_scheduled_at,
                ws_wakeup_raw=ws_wakeup_raw,
                exit_code=exit_code,
                had_exception=had_exception,
                stdout=full_stdout,
                stderr=stderr,
            )
            called_sched_next = next_sched.get("source") == "agent_schedule_next"

            if final_meta is None:
                final_meta = {
                    **status_record,
                    "status": "failed",
                    "finished_at": now_utc.isoformat(),
                    "duration_seconds": round(time.time() - t0, 2),
                    "exit_code": exit_code,
                    "stdout_lines": len(stdout_chunks),
                    "prompt": prompt,
                }
            final_meta["final_message"] = parsed["final_message"]
            final_meta["usage"] = parsed["usage"]
            final_meta["called_schedule_next"] = called_sched_next
            final_meta["rate_limited"] = bool(rl_hit)
            final_meta["next_schedule"] = next_sched

            state_vol.reload()
            write_json(sched_path, next_sched)
            write_json(meta_path, final_meta)
            write_json(run_status_path, final_meta)
            state_vol.commit()

            alert_reasons: List[str] = []
            if not called_sched_next:
                alert_reasons.append("missed_schedule_next")
            if had_exception:
                alert_reasons.append("exception")
            if exit_code is not None and exit_code != 0:
                alert_reasons.append(f"exit_code_{exit_code}")
            if rl_hit:
                alert_reasons.append("rate_limited")
            if parsed.get("is_cli_error"):
                alert_reasons.append("cli_error")

            if alert_reasons:
                subj, txt, html_b = format_turn_alert_email(
                    instance_key, turn, alert_reasons, final_meta, next_sched, stderr
                )
                send_email(subj, txt, html_b)
        except Exception as exc:
            print(f"[run_instance_turn] Post-turn finalize/alert error: {exc}")

        try:
            sb.terminate(wait=True)
        except Exception:
            pass
        for lk in (turn_lock_key, active_lock_key):
            try:
                lock_dict.pop(lk)
            except Exception:
                pass


def run_scheduler_tick(spawn_turn_fn: Callable[[str, int, bool], Any]) -> Dict[str, Any]:
    """Dispatch self-scheduled agent turns and take hourly channel metrics snapshots."""
    now_utc = datetime.now(timezone.utc)
    now_pt = now_utc.astimezone(PT_TZ)
    state_vol.reload()

    triggered: List[str] = []
    skipped: Dict[str, str] = {}

    for inst_key, inst in INSTANCES.items():
        if not inst.enabled:
            skipped[inst_key] = "disabled"
            continue
        if now_pt < START_AT_PT:
            skipped[inst_key] = "before_start_window"
            continue
        if now_pt > END_AT_PT:
            skipped[inst_key] = "after_end_window"
            continue

        active_lock = lock_dict.get(f"active_{inst_key}")
        if active_lock and (time.time() - active_lock.get("ts", 0)) < SANDBOX_TIMEOUT_S + 300:
            skipped[inst_key] = f"locked_turn_{active_lock.get('turn')}"
            continue

        sched_path = Path(f"/state/schedules/{inst_key}.json")
        if not sched_path.exists():
            if Path(f"/state/runs/{inst_key}_turn_000.json").exists():
                skipped[inst_key] = "turn_000_exists_no_schedule"
            else:
                spawn_turn_fn(inst_key, 0, False)
                triggered.append(f"{inst_key}_turn_000")
            continue

        try:
            sched = json.loads(sched_path.read_text(encoding="utf-8"))
            next_wakeup_utc = datetime.fromisoformat(sched["next_wakeup_utc"]).astimezone(timezone.utc)
            next_turn = int(sched["next_turn"])
        except Exception as exc:
            skipped[inst_key] = f"bad_schedule:{exc}"
            continue

        if now_utc >= next_wakeup_utc:
            spawn_turn_fn(inst_key, next_turn, False)
            triggered.append(f"{inst_key}_turn_{next_turn:03d}")
        else:
            mins_left = round((next_wakeup_utc - now_utc).total_seconds() / 60.0, 1)
            skipped[inst_key] = f"sleeping_{mins_left}m_until_turn_{next_turn:03d}"

    metrics_ran = False
    hour_key = now_pt.strftime("%Y-%m-%d_%H")
    last_hour_path = Path("/state/metrics/last_hour_key.txt")
    if START_AT_PT - timedelta(hours=2) <= now_pt <= END_AT_PT + timedelta(days=3):
        last_key = last_hour_path.read_text(encoding="utf-8").strip() if last_hour_path.exists() else ""
        if last_key != hour_key:
            try:
                snapshot_all_channels_metrics()
                state_vol.reload()
                last_hour_path.parent.mkdir(parents=True, exist_ok=True)
                last_hour_path.write_text(hour_key + "\n", encoding="utf-8")
                state_vol.commit()
                metrics_ran = True
            except Exception:
                metrics_ran = False

    return {
        "timestamp_pt": now_pt.isoformat(),
        "day_float": challenge_day_float(now_pt),
        "triggered": triggered,
        "skipped": skipped,
        "metrics_ran": metrics_ran,
    }


def run_launch_turn_zero(spawn_turn_fn: Callable[[str, int, bool], Any], force: bool = False) -> Dict[str, Any]:
    """Spawn Turn 0 simultaneously for all enabled instances."""
    state_vol.reload()
    launched: List[str] = []
    skipped: Dict[str, str] = {}
    for inst_key, inst in INSTANCES.items():
        if not inst.enabled:
            skipped[inst_key] = "disabled"
            continue
        if not force:
            if Path(f"/state/runs/{inst_key}_turn_000.json").exists():
                skipped[inst_key] = "turn_000_already_exists"
                continue
            active = lock_dict.get(f"active_{inst_key}")
            if active and (time.time() - active.get("ts", 0)) < SANDBOX_TIMEOUT_S + 300:
                skipped[inst_key] = f"active_lock_turn_{active.get('turn')}"
                continue
        spawn_turn_fn(inst_key, 0, force)
        launched.append(f"{inst_key}_turn_000")
    return {
        "launched": launched,
        "skipped": skipped,
        "timestamp_pt": datetime.now(PT_TZ).isoformat(),
    }
