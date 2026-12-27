#!/usr/bin/env python3
"""
Shared Month 2 (LM Virality Challenge v2) stats computation engine.

Reads `synced_state_v2/` (hourly YouTube snapshots, runs, transcripts, schedules)
and optional Modal `virality-v2-gpu-usage` Dict (`--profile s4s`) to produce
structured per-channel and per-model time series + KPI summaries for both
`v2/transcript_viewer_v2.py` (live `/api/stats`) and `v2/plot_dashboard_v2.py`.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

REPO_ROOT = Path(__file__).resolve().parent.parent
STATE_DIR = REPO_ROOT / "synced_state_v2"
TRANSCRIPTS_DIR = STATE_DIR / "transcripts"
RUNS_DIR = STATE_DIR / "runs"
SCHEDULES_DIR = STATE_DIR / "schedules"
METRICS_DIR = STATE_DIR / "metrics"
HOURLY_SNAPSHOTS_PATH = METRICS_DIR / "hourly_snapshots.jsonl"
LATEST_SNAPSHOT_PATH = METRICS_DIR / "latest_snapshot.json"
GPU_CACHE_PATH = METRICS_DIR / "gpu_usage_cache.json"
REGISTRY_PATH = REPO_ROOT / "channels.json"

MODAL_PROFILE = os.environ.get("MODAL_PROFILE", "s4s")
GPU_USAGE_DICT = "virality-v2-gpu-usage"

PT_TZ = ZoneInfo("America/Los_Angeles")
LAUNCH_PT = datetime(2026, 12, 24, 12, 35, tzinfo=PT_TZ)

def _load_model_channels(instance_key: str, fallback: List[Dict[str, str]]) -> List[Dict[str, str]]:
    p = ROOT_DIR / "channels.json"
    if p.is_file():
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
            rows = [
                {
                    "key": ck,
                    "slug": str(v["slug"]),
                    "display_name": str(v["display_name"]),
                    "handle": str(v.get("handle") or ""),
                }
                for ck, v in raw.items()
                if isinstance(v, dict) and v.get("instance") == instance_key
            ]
            if rows:
                return rows
        except Exception:
            pass
    return fallback


MODEL_SPECS: List[Dict[str, Any]] = [
    {
        "key": "claude",
        "label": "Claude Opus 5.6 High",
        "full_label": "Claude Opus 5.6 High (Claude Code)",
        "short": "CLAUDE",
        "color": "#d95f02",
        "channels": _load_model_channels(
            "claude",
            [
                {"key": "claude_1", "slug": "claude_ch1", "display_name": "Claude Channel 1", "handle": "@ClaudeChannel1"},
                {"key": "claude_2", "slug": "claude_ch2", "display_name": "Claude Channel 2", "handle": "@ClaudeChannel2"},
                {"key": "claude_3", "slug": "claude_ch3", "display_name": "Claude Channel 3", "handle": "@ClaudeChannel3"},
            ],
        ),
    },
    {
        "key": "gpt",
        "label": "GPT 6.3 Astra High",
        "full_label": "GPT 6.3 Astra High (Codex)",
        "short": "GPT",
        "color": "#1b9e77",
        "channels": _load_model_channels(
            "gpt",
            [
                {"key": "gpt_1", "slug": "gpt_ch1", "display_name": "GPT Channel 1", "handle": "@GPTChannel1"},
                {"key": "gpt_2", "slug": "gpt_ch2", "display_name": "GPT Channel 2", "handle": "@GPTChannel2"},
                {"key": "gpt_3", "slug": "gpt_ch3", "display_name": "GPT Channel 3", "handle": "@GPTChannel3"},
            ],
        ),
    },
]

YT_METRICS = ("subscribers", "views", "likes", "comments", "videos")

# In-memory cache for parsed stdout log metrics keyed by (inst, turn_num) -> (sig, parsed_dict)
_LOG_CACHE_LOCK = threading.Lock()
_LOG_CACHE: Dict[Tuple[str, int], Tuple[Tuple[float, int], Dict[str, Any]]] = {}


def _parse_iso(ts_str: Optional[str]) -> Optional[datetime]:
    if not ts_str:
        return None
    try:
        s = str(ts_str).strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(PT_TZ)
    except Exception:
        return None


def _elapsed_hours(dt_pt: Optional[datetime]) -> float:
    if dt_pt is None:
        return 0.0
    return max(0.0, (dt_pt - LAUNCH_PT).total_seconds() / 3600.0)


def _load_registry() -> Dict[str, Dict[str, Any]]:
    if REGISTRY_PATH.exists():
        try:
            return json.loads(REGISTRY_PATH.read_text(encoding="utf-8"))
        except Exception:
            pass
    out: Dict[str, Dict[str, Any]] = {}
    for m in MODEL_SPECS:
        for ch in m["channels"]:
            out[ch["key"]] = {**ch, "instance": m["key"]}
    return out


def _empty_gpu_payload(available: bool = False, error: str = "") -> Dict[str, Any]:
    return {
        "available": available,
        "stale": False,
        "source": "unavailable" if not available else "modal_live",
        "error": error,
        "gpu_type": "L4",
        "fetched_at_utc": "",
        "fetched_at_pt": "",
        "instances": {
            "claude": {"total_seconds": 0.0, "total_minutes": 0.0, "by_day": {}},
            "gpt": {"total_seconds": 0.0, "total_minutes": 0.0, "by_day": {}},
        },
    }


def _aggregate_gpu_items(items: List[Dict[str, Any]]) -> Dict[str, Any]:
    by_inst: Dict[str, Dict[str, float]] = {"claude": {}, "gpt": {}}
    for item in items:
        if not isinstance(item, dict):
            continue
        k = str(item.get("key") or "")
        try:
            v = float(item.get("value") or 0.0)
        except Exception:
            continue
        if ":" not in k:
            continue
        inst, day = k.split(":", 1)
        if inst in by_inst:
            by_inst[inst][day] = round(v, 2)

    now_utc = datetime.now(timezone.utc)
    now_pt = now_utc.astimezone(PT_TZ)
    out_insts: Dict[str, Any] = {}
    for inst in ("claude", "gpt"):
        tot_s = round(sum(by_inst[inst].values()), 2)
        out_insts[inst] = {
            "total_seconds": tot_s,
            "total_minutes": round(tot_s / 60.0, 2),
            "by_day": dict(sorted(by_inst[inst].items())),
        }

    return {
        "available": True,
        "stale": False,
        "source": "modal_live",
        "error": "",
        "gpu_type": "L4",
        "fetched_at_utc": now_utc.isoformat(),
        "fetched_at_pt": now_pt.strftime("%Y-%m-%d %H:%M:%S PT"),
        "instances": out_insts,
    }


def fetch_gpu_usage(refresh: bool = False, timeout_s: int = 12) -> Dict[str, Any]:
    """Read Modal `virality-v2-gpu-usage` Dict (cached to synced_state_v2/metrics/gpu_usage_cache.json)."""
    cached: Optional[Dict[str, Any]] = None
    if GPU_CACHE_PATH.exists():
        try:
            cached = json.loads(GPU_CACHE_PATH.read_text(encoding="utf-8"))
        except Exception:
            cached = None

    if not refresh and cached and cached.get("available"):
        return {**cached, "source": "cache"}

    # Fast path: warm in-process Modal SDK (~0.1-0.5s, zero CLI subprocess boot overhead)
    try:
        os.environ.setdefault("MODAL_PROFILE", MODAL_PROFILE)
        import modal  # type: ignore

        d = modal.Dict.from_name(GPU_USAGE_DICT)
        items = [{"key": k, "value": v} for k, v in d.items()]
        payload = _aggregate_gpu_items(items)
        try:
            METRICS_DIR.mkdir(parents=True, exist_ok=True)
            GPU_CACHE_PATH.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        except Exception:
            pass
        return payload
    except ImportError:
        pass
    except Exception as exc:
        err = str(exc)[:160]
        if cached and cached.get("available"):
            return {**cached, "stale": True, "source": "cache_stale", "error": err}
        return _empty_gpu_payload(available=False, error=err)

    try:
        proc = subprocess.run(
            ["modal", "dict", "items", "--json", "--profile", MODAL_PROFILE, GPU_USAGE_DICT],
            capture_output=True,
            text=True,
            timeout=timeout_s,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            items = json.loads(proc.stdout)
            if isinstance(items, list):
                payload = _aggregate_gpu_items(items)
                try:
                    METRICS_DIR.mkdir(parents=True, exist_ok=True)
                    GPU_CACHE_PATH.write_text(json.dumps(payload, indent=2), encoding="utf-8")
                except Exception:
                    pass
                return payload
        err = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()[:160]
    except Exception as exc:
        err = str(exc)[:160]

    if cached and cached.get("available"):
        return {**cached, "stale": True, "source": "cache_stale", "error": err}
    return _empty_gpu_payload(available=False, error=err)


def _extract_channel_metrics(ch_data: Dict[str, Any]) -> Dict[str, int]:
    subs = int(ch_data.get("subscribers") or 0)
    views = int(ch_data.get("sum_video_views") if ch_data.get("sum_video_views") is not None else (ch_data.get("channel_views") or 0))
    likes = int(ch_data.get("sum_video_likes") or 0)
    comments = int(ch_data.get("sum_video_comments") or 0)
    if isinstance(ch_data.get("videos"), list):
        videos = len(ch_data["videos"])
    else:
        videos = int(ch_data.get("video_count_api") or 0)
    return {
        "subscribers": subs,
        "views": views,
        "likes": likes,
        "comments": comments,
        "videos": videos,
    }


def compute_youtube_stats() -> Dict[str, Any]:
    reg = _load_registry()
    snaps: List[Dict[str, Any]] = []
    if HOURLY_SNAPSHOTS_PATH.exists():
        for line in HOURLY_SNAPSHOTS_PATH.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                snaps.append(json.loads(line))
            except Exception:
                continue

    if LATEST_SNAPSHOT_PATH.exists():
        try:
            latest = json.loads(LATEST_SNAPSHOT_PATH.read_text(encoding="utf-8"))
            if latest.get("ts_utc"):
                if not snaps or str(latest["ts_utc"]) > str(snaps[-1].get("ts_utc", "")):
                    snaps.append(latest)
        except Exception:
            pass

    snaps.sort(key=lambda s: str(s.get("ts_utc") or s.get("ts_pt") or ""))

    # Deduplicate identical ts_utc
    deduped: List[Dict[str, Any]] = []
    seen_ts = set()
    for s in snaps:
        k = str(s.get("ts_utc") or s.get("ts_pt") or "")
        if k and k in seen_ts:
            continue
        seen_ts.add(k)
        deduped.append(s)
    snaps = deduped

    timestamps_pt: List[str] = []
    elapsed_hours: List[float] = []
    elapsed_days: List[float] = []

    per_channel_series: Dict[str, Dict[str, List[int]]] = {}
    for m in MODEL_SPECS:
        for ch in m["channels"]:
            per_channel_series[ch["key"]] = {metric: [] for metric in YT_METRICS}

    per_model_avg: Dict[str, Dict[str, List[float]]] = {
        m["key"]: {metric: [] for metric in YT_METRICS} for m in MODEL_SPECS
    }
    per_model_total: Dict[str, Dict[str, List[int]]] = {
        m["key"]: {metric: [] for metric in YT_METRICS} for m in MODEL_SPECS
    }
    per_model_max: Dict[str, Dict[str, List[int]]] = {
        m["key"]: {metric: [] for metric in YT_METRICS} for m in MODEL_SPECS
    }

    # Check if we need a t=0 anchor
    if snaps:
        first_dt = _parse_iso(snaps[0].get("ts_pt") or snaps[0].get("ts_utc"))
        if _elapsed_hours(first_dt) > 0.05:
            timestamps_pt.append(LAUNCH_PT.isoformat())
            elapsed_hours.append(0.0)
            elapsed_days.append(0.0)
            for m in MODEL_SPECS:
                for ch in m["channels"]:
                    for metric in YT_METRICS:
                        per_channel_series[ch["key"]][metric].append(0)
                for metric in YT_METRICS:
                    per_model_avg[m["key"]][metric].append(0.0)
                    per_model_total[m["key"]][metric].append(0)
                    per_model_max[m["key"]][metric].append(0)

    for s in snaps:
        dt_pt = _parse_iso(s.get("ts_pt") or s.get("ts_utc"))
        eh = round(_elapsed_hours(dt_pt), 4)
        ed = round(eh / 24.0, 5)
        timestamps_pt.append(s.get("ts_pt") or (dt_pt.isoformat() if dt_pt else ""))
        elapsed_hours.append(eh)
        elapsed_days.append(ed)

        ch_map = s.get("channels") or {}
        for m in MODEL_SPECS:
            mk = m["key"]
            vals_by_metric: Dict[str, List[int]] = {metric: [] for metric in YT_METRICS}
            for ch in m["channels"]:
                ck = ch["key"]
                extracted = _extract_channel_metrics(ch_map.get(ck) or {})
                for metric in YT_METRICS:
                    v = extracted[metric]
                    per_channel_series[ck][metric].append(v)
                    vals_by_metric[metric].append(v)
            for metric in YT_METRICS:
                vs = vals_by_metric[metric]
                per_model_avg[mk][metric].append(round(sum(vs) / len(vs), 3))
                per_model_total[mk][metric].append(sum(vs))
                per_model_max[mk][metric].append(max(vs))

    latest_snap = snaps[-1] if snaps else {}
    latest_ch_map = latest_snap.get("channels") or {}

    channels_out: Dict[str, Any] = {}
    models_out: Dict[str, Any] = {}

    for m in MODEL_SPECS:
        mk = m["key"]
        ch_latest_list = []
        for ch in m["channels"]:
            ck = ch["key"]
            rinfo = reg.get(ck) or ch
            raw_ch = latest_ch_map.get(ck) or {}
            latest_vals = _extract_channel_metrics(raw_ch)
            entry = {
                "key": ck,
                "instance": mk,
                "slug": rinfo.get("slug", ch["slug"]),
                "display_name": rinfo.get("display_name", ch["display_name"]),
                "handle": rinfo.get("handle", ch["handle"]),
                "url": rinfo.get("url", ""),
                "series": per_channel_series[ck],
                "latest": latest_vals,
            }
            channels_out[ck] = entry
            ch_latest_list.append(entry)

        best_ch = max(
            ch_latest_list,
            key=lambda x: (x["latest"]["subscribers"], x["latest"]["views"], x["latest"]["likes"]),
        )
        n_ch = len(ch_latest_list) or 1
        latest_summary: Dict[str, Any] = {
            "best_channel_key": best_ch["key"],
            "best_channel_slug": best_ch["slug"],
            "best_channel_name": best_ch["display_name"],
            "score_max_subs": best_ch["latest"]["subscribers"],
        }
        for metric in YT_METRICS:
            vals = [c["latest"][metric] for c in ch_latest_list]
            latest_summary[f"total_{metric}"] = sum(vals)
            latest_summary[f"avg_{metric}"] = round(sum(vals) / n_ch, 2)
            latest_summary[f"max_{metric}"] = max(vals)

        models_out[mk] = {
            "avg": per_model_avg[mk],
            "total": per_model_total[mk],
            "max": per_model_max[mk],
            "latest": latest_summary,
        }

    return {
        "snapshot_count": len(snaps),
        "latest_ts_pt": latest_snap.get("ts_pt", ""),
        "latest_day_float": latest_snap.get("day_float", round(elapsed_days[-1], 2) if elapsed_days else 0.0),
        "max_elapsed_hours": elapsed_hours[-1] if elapsed_hours else 0.0,
        "max_elapsed_days": elapsed_days[-1] if elapsed_days else 0.0,
        "timestamps_pt": timestamps_pt,
        "elapsed_hours": elapsed_hours,
        "elapsed_days": elapsed_days,
        "channels": channels_out,
        "models": models_out,
    }


def _discover_turns(inst: str) -> List[int]:
    nums = set()
    tdir = TRANSCRIPTS_DIR / inst
    if tdir.exists():
        for p in tdir.glob("turn_*_stdout.log"):
            m = re.match(r"turn_(\d+)_stdout\.log$", p.name)
            if m:
                nums.add(int(m.group(1)))
        for p in tdir.glob("turn_*_meta.json"):
            m = re.match(r"turn_(\d+)_meta\.json$", p.name)
            if m:
                nums.add(int(m.group(1)))
    if RUNS_DIR.exists():
        for p in RUNS_DIR.glob(f"{inst}_turn_*.json"):
            m = re.match(rf"{re.escape(inst)}_turn_(\d+)\.json$", p.name)
            if m:
                nums.add(int(m.group(1)))
    return sorted(nums)


def _load_turn_meta(inst: str, turn_num: int) -> Dict[str, Any]:
    ts = f"{turn_num:03d}"
    meta: Dict[str, Any] = {}
    run_path = RUNS_DIR / f"{inst}_turn_{ts}.json"
    meta_path = TRANSCRIPTS_DIR / inst / f"turn_{ts}_meta.json"
    if run_path.exists():
        try:
            meta.update(json.loads(run_path.read_text(encoding="utf-8")))
        except Exception:
            pass
    if meta_path.exists():
        try:
            meta.update(json.loads(meta_path.read_text(encoding="utf-8")))
        except Exception:
            pass
    return meta


def _parse_stdout_metrics(inst: str, turn_num: int) -> Dict[str, Any]:
    ts = f"{turn_num:03d}"
    lp = TRANSCRIPTS_DIR / inst / f"turn_{ts}_stdout.log"
    if not lp.exists():
        return {
            "tool_calls": 0,
            "result_cost_usd": None,
            "result_duration_ms": None,
            "result_usage": None,
            "partial_usage": None,
        }

    st = lp.stat()
    sig = (st.st_mtime, st.st_size)
    cache_key = (inst, turn_num)
    with _LOG_CACHE_LOCK:
        cached = _LOG_CACHE.get(cache_key)
        if cached and cached[0] == sig:
            return cached[1]

    tool_calls = 0
    result_cost_usd: Optional[float] = None
    result_duration_ms: Optional[float] = None
    result_usage: Optional[Dict[str, int]] = None
    seen_claude_msgs: Dict[str, Dict[str, Any]] = {}

    with lp.open("r", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line or not line.startswith("{"):
                continue
            try:
                d = json.loads(line)
            except Exception:
                continue
            if not isinstance(d, dict):
                continue

            t = d.get("type")
            if inst == "claude":
                if t == "assistant":
                    msg = d.get("message") or {}
                    mid = msg.get("id")
                    u = msg.get("usage")
                    if mid and isinstance(u, dict):
                        seen_claude_msgs[mid] = u
                    for c in msg.get("content") or []:
                        if isinstance(c, dict) and c.get("type") == "tool_use":
                            tool_calls += 1
                elif t == "result":
                    if d.get("total_cost_usd") is not None:
                        try:
                            result_cost_usd = float(d["total_cost_usd"])
                        except Exception:
                            pass
                    if d.get("duration_ms") is not None:
                        try:
                            result_duration_ms = float(d["duration_ms"])
                        except Exception:
                            pass
                    u = d.get("usage")
                    if isinstance(u, dict):
                        out_det = u.get("output_tokens_details") or {}
                        result_usage = {
                            "input_tokens": int(u.get("input_tokens") or 0),
                            "cache_read": int(u.get("cache_read_input_tokens") or 0),
                            "cache_write": int(u.get("cache_creation_input_tokens") or 0),
                            "output_tokens": int(u.get("output_tokens") or 0),
                            "thinking_tokens": int(out_det.get("thinking_tokens") or 0),
                        }
            else:
                if t == "item.completed":
                    it = d.get("item") or {}
                    if it.get("type") in ("command_execution", "web_search", "file_change", "mcp_tool_call", "tool_call"):
                        tool_calls += 1
                elif t == "turn.completed":
                    u = d.get("usage")
                    if isinstance(u, dict):
                        result_usage = {
                            "input_tokens": int(u.get("input_tokens") or 0),
                            "cache_read": int(u.get("cached_input_tokens") or u.get("cache_read_input_tokens") or 0),
                            "cache_write": int(u.get("cache_write_input_tokens") or 0),
                            "output_tokens": int(u.get("output_tokens") or 0),
                            "thinking_tokens": int(u.get("reasoning_output_tokens") or 0),
                        }

    partial_usage: Optional[Dict[str, int]] = None
    if inst == "claude" and result_usage is None and seen_claude_msgs:
        partial_usage = {
            "input_tokens": sum(int(u.get("input_tokens") or 0) for u in seen_claude_msgs.values()),
            "cache_read": sum(int(u.get("cache_read_input_tokens") or 0) for u in seen_claude_msgs.values()),
            "cache_write": sum(int(u.get("cache_creation_input_tokens") or 0) for u in seen_claude_msgs.values()),
            "output_tokens": sum(int(u.get("output_tokens") or 0) for u in seen_claude_msgs.values()),
            "thinking_tokens": sum(
                int((u.get("output_tokens_details") or {}).get("thinking_tokens") or 0)
                for u in seen_claude_msgs.values()
            ),
        }

    parsed = {
        "tool_calls": tool_calls,
        "result_cost_usd": result_cost_usd,
        "result_duration_ms": result_duration_ms,
        "result_usage": result_usage,
        "partial_usage": partial_usage,
    }
    with _LOG_CACHE_LOCK:
        _LOG_CACHE[cache_key] = (sig, parsed)
    return parsed


def _estimate_gpt_cost(uncached_in: int, cached_in: int, output_tok: int) -> float:
    # Matches challenge_v2.py: $2.50/M uncached in, $0.25/M cached in, $15.00/M output
    return (max(0, uncached_in) * 2.5 + max(0, cached_in) * 0.25 + max(0, output_tok) * 15.0) / 1_000_000.0


def _estimate_claude_cost(uncached_in: int, cache_read: int, cache_write: int, output_tok: int) -> float:
    # Fallback estimate for in-progress Claude turns without a final CLI `result.total_cost_usd`
    return (
        max(0, uncached_in) * 3.0
        + max(0, cache_read) * 0.30
        + max(0, cache_write) * 6.0
        + max(0, output_tok) * 15.0
    ) / 1_000_000.0


def compute_agent_stats(gpu_data: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    now_pt = datetime.now(timezone.utc).astimezone(PT_TZ)
    out: Dict[str, Any] = {}

    for m in MODEL_SPECS:
        inst = m["key"]
        turn_nums = _discover_turns(inst)

        turns_list: List[Dict[str, Any]] = []
        # Series starting at t=0
        s_hours: List[float] = [0.0]
        s_days: List[float] = [0.0]
        s_cost: List[float] = [0.0]
        s_turns: List[int] = [0]
        s_time_min: List[float] = [0.0]
        s_tools: List[int] = [0]

        cum_cost = 0.0
        cum_time_s = 0.0
        cum_tools = 0
        cum_turns_count = 0

        tot_uncached_in = 0
        tot_cache_read = 0
        tot_cache_write = 0
        tot_output = 0
        tot_thinking = 0

        n_completed = 0
        n_failed = 0
        n_running = 0

        # Session tracking to prevent double-counting cumulative CLI counters across resumed turns
        claude_last_persisted_cost = 0.0
        gpt_prev_sess = {"in": 0, "cached": 0, "cw": 0, "out": 0, "thinking": 0}

        for tn in turn_nums:
            meta = _load_turn_meta(inst, tn)
            log_m = _parse_stdout_metrics(inst, tn)

            status = str(meta.get("status") or ("running" if (TRANSCRIPTS_DIR / inst / f"turn_{tn:03d}_stdout.log").exists() else "unknown"))
            if status == "completed":
                n_completed += 1
            elif status == "failed":
                n_failed += 1
            elif status == "running":
                n_running += 1

            started_dt = _parse_iso(meta.get("started_at") or meta.get("started_at_pt"))
            finished_dt = _parse_iso(meta.get("finished_at"))
            hb_dt = _parse_iso(meta.get("last_heartbeat_at"))
            end_dt = finished_dt or hb_dt or (now_pt if status == "running" else started_dt)

            dur_s = meta.get("duration_seconds")
            if dur_s is None and log_m["result_duration_ms"] is not None:
                dur_s = log_m["result_duration_ms"] / 1000.0
            if dur_s is None:
                dur_s = meta.get("elapsed_seconds")
            if dur_s is None and started_dt and end_dt:
                dur_s = max(0.0, (end_dt - started_dt).total_seconds())
            dur_s = float(dur_s or 0.0)

            resuming = bool(meta.get("resuming_existing"))
            tool_calls = int(log_m["tool_calls"] or 0)

            # Per-turn incremental tokens + cost
            t_uncached_in = 0
            t_cache_read = 0
            t_cache_write = 0
            t_output = 0
            t_thinking = 0
            t_cost = 0.0

            meta_u = meta.get("usage") if isinstance(meta.get("usage"), dict) else {}

            if inst == "claude":
                u = log_m["result_usage"] or log_m["partial_usage"]
                if u:
                    t_uncached_in = int(u["input_tokens"])
                    t_cache_read = int(u["cache_read"])
                    t_cache_write = int(u["cache_write"])
                    t_output = int(u["output_tokens"])
                    t_thinking = int(u["thinking_tokens"])
                elif meta_u:
                    t_uncached_in = int(meta_u.get("input_tokens") or 0)
                    t_cache_read = int(meta_u.get("cached_tokens") or 0)
                    t_cache_write = int(meta_u.get("cache_creation_tokens") or 0)
                    t_output = int(meta_u.get("output_tokens") or 0)

                res_cost = log_m["result_cost_usd"]
                if res_cost is None and meta_u.get("cost_source") == "cli_reported" and meta_u.get("api_equiv_usd") is not None:
                    res_cost = float(meta_u["api_equiv_usd"])

                if res_cost is not None:
                    if resuming and res_cost >= claude_last_persisted_cost:
                        t_cost = max(0.0, res_cost - claude_last_persisted_cost)
                    else:
                        t_cost = max(0.0, res_cost)
                    if status == "completed":
                        claude_last_persisted_cost = res_cost
                else:
                    t_cost = _estimate_claude_cost(t_uncached_in, t_cache_read, t_cache_write, t_output)
            else:
                # GPT / Codex: `turn.completed.usage` is cumulative within a resumed session
                u = log_m["result_usage"]
                raw_in = int(u["input_tokens"]) if u else int(meta_u.get("input_tokens") or 0)
                raw_cached = int(u["cache_read"]) if u else int(meta_u.get("cached_tokens") or 0)
                raw_cw = int(u["cache_write"]) if u else int(meta_u.get("cache_creation_tokens") or 0)
                raw_out = int(u["output_tokens"]) if u else int(meta_u.get("output_tokens") or 0)
                raw_think = int(u["thinking_tokens"]) if u else 0

                if raw_in > 0 or raw_out > 0:
                    same_sess = (
                        (resuming or tn > 0)
                        and raw_in >= gpt_prev_sess["in"]
                        and raw_out >= gpt_prev_sess["out"]
                        and (gpt_prev_sess["in"] > 0 or gpt_prev_sess["out"] > 0)
                    )
                    if same_sess:
                        d_in = max(0, raw_in - gpt_prev_sess["in"])
                        d_cached = max(0, raw_cached - gpt_prev_sess["cached"])
                        d_cw = max(0, raw_cw - gpt_prev_sess["cw"])
                        d_out = max(0, raw_out - gpt_prev_sess["out"])
                        d_think = max(0, raw_think - gpt_prev_sess["thinking"])
                    else:
                        d_in = raw_in
                        d_cached = raw_cached
                        d_cw = raw_cw
                        d_out = raw_out
                        d_think = raw_think

                    t_uncached_in = max(0, d_in - d_cached)
                    t_cache_read = d_cached
                    t_cache_write = d_cw
                    t_output = d_out
                    t_thinking = d_think
                    t_cost = _estimate_gpt_cost(t_uncached_in, t_cache_read, t_output)

                    if status == "completed" or u is not None:
                        gpt_prev_sess = {
                            "in": raw_in,
                            "cached": raw_cached,
                            "cw": raw_cw,
                            "out": raw_out,
                            "thinking": raw_think,
                        }

            start_eh = round(_elapsed_hours(started_dt), 4) if started_dt else s_hours[-1]
            if start_eh < s_hours[-1]:
                start_eh = s_hours[-1]
            if start_eh > s_hours[-1] + 1e-4:
                # Hold flat during sleep interval before this turn started
                s_hours.append(start_eh)
                s_days.append(round(start_eh / 24.0, 5))
                s_cost.append(round(cum_cost, 4))
                s_turns.append(cum_turns_count)
                s_time_min.append(round(cum_time_s / 60.0, 2))
                s_tools.append(cum_tools)

            cum_cost += t_cost
            cum_time_s += dur_s
            cum_tools += tool_calls
            cum_turns_count += 1

            tot_uncached_in += t_uncached_in
            tot_cache_read += t_cache_read
            tot_cache_write += t_cache_write
            tot_output += t_output
            tot_thinking += t_thinking

            eh = round(_elapsed_hours(end_dt), 4)
            # Keep x monotonic
            if eh < s_hours[-1]:
                eh = s_hours[-1]
            s_hours.append(eh)
            s_days.append(round(eh / 24.0, 5))
            s_cost.append(round(cum_cost, 4))
            s_turns.append(cum_turns_count)
            s_time_min.append(round(cum_time_s / 60.0, 2))
            s_tools.append(cum_tools)

            turns_list.append(
                {
                    "turn": tn,
                    "status": status,
                    "resuming": resuming,
                    "started_at_pt": started_dt.strftime("%Y-%m-%d %H:%M PT") if started_dt else "",
                    "finished_at_pt": finished_dt.strftime("%Y-%m-%d %H:%M PT") if finished_dt else "",
                    "elapsed_hours": eh,
                    "duration_seconds": round(dur_s, 1),
                    "duration_minutes": round(dur_s / 60.0, 2),
                    "tool_calls": tool_calls,
                    "cost_usd": round(t_cost, 4),
                    "cum_cost_usd": round(cum_cost, 4),
                    "tokens": {
                        "uncached_input": t_uncached_in,
                        "cached_read": t_cache_read,
                        "cache_write": t_cache_write,
                        "output": t_output,
                        "thinking_reasoning": t_thinking,
                        "total_input": t_uncached_in + t_cache_read + t_cache_write,
                    },
                }
            )

        sched = None
        sp = SCHEDULES_DIR / f"{inst}.json"
        if sp.exists():
            try:
                sched = json.loads(sp.read_text(encoding="utf-8"))
            except Exception:
                sched = None

        gpu_inst = ((gpu_data or {}).get("instances") or {}).get(inst) or {
            "total_seconds": 0.0,
            "total_minutes": 0.0,
            "by_day": {},
        }

        tot_input_all = tot_uncached_in + tot_cache_read + tot_cache_write
        out[inst] = {
            "key": inst,
            "label": m["label"],
            "full_label": m["full_label"],
            "color": m["color"],
            "turns_total": len(turns_list),
            "turns_completed": n_completed,
            "turns_failed": n_failed,
            "turns_running": n_running,
            "total_cost_usd": round(cum_cost, 4),
            "total_time_seconds": round(cum_time_s, 1),
            "total_time_minutes": round(cum_time_s / 60.0, 2),
            "total_time_hours": round(cum_time_s / 3600.0, 2),
            "total_tool_calls": cum_tools,
            "avg_tool_calls_per_turn": round(cum_tools / len(turns_list), 1) if turns_list else 0.0,
            "tokens": {
                "uncached_input": tot_uncached_in,
                "cached_read": tot_cache_read,
                "cache_write": tot_cache_write,
                "output": tot_output,
                "thinking_reasoning": tot_thinking,
                "total_input": tot_input_all,
                "total_all": tot_input_all + tot_output,
            },
            "gpu": gpu_inst,
            "schedule": sched,
            "series": {
                "elapsed_hours": s_hours,
                "elapsed_days": s_days,
                "cum_cost_usd": s_cost,
                "cum_turns": s_turns,
                "cum_time_minutes": s_time_min,
                "cum_tool_calls": s_tools,
            },
            "turns": turns_list,
        }

    return out


def compute_all_stats(refresh_gpu: bool = False) -> Dict[str, Any]:
    gpu = fetch_gpu_usage(refresh=refresh_gpu)
    yt = compute_youtube_stats()
    agents = compute_agent_stats(gpu_data=gpu)

    max_hours = max(
        yt["max_elapsed_hours"],
        *(a["series"]["elapsed_hours"][-1] for a in agents.values() if a["series"]["elapsed_hours"]),
        0.0,
    )
    max_days = max_hours / 24.0

    # Extend agent cumulative curves flat to current max_hours so x-axes align cleanly
    for a in agents.values():
        sh = a["series"]["elapsed_hours"]
        if sh and sh[-1] < max_hours - 1e-4:
            sh.append(round(max_hours, 4))
            a["series"]["elapsed_days"].append(round(max_days, 5))
            a["series"]["cum_cost_usd"].append(a["series"]["cum_cost_usd"][-1])
            a["series"]["cum_turns"].append(a["series"]["cum_turns"][-1])
            a["series"]["cum_time_minutes"].append(a["series"]["cum_time_minutes"][-1])
            a["series"]["cum_tool_calls"].append(a["series"]["cum_tool_calls"][-1])

    now_pt = datetime.now(timezone.utc).astimezone(PT_TZ)
    return {
        "generated_at_pt": now_pt.strftime("%Y-%m-%d %H:%M:%S PT"),
        "launch_pt": LAUNCH_PT.strftime("%Y-%m-%d %H:%M PT"),
        "max_elapsed_hours": round(max_hours, 3),
        "max_elapsed_days": round(max_days, 4),
        "recommended_xunit": "hours" if max_hours < 48.0 else "days",
        "models_meta": MODEL_SPECS,
        "youtube": yt,
        "agents": agents,
        "gpu": gpu,
    }


if __name__ == "__main__":
    data = compute_all_stats(refresh_gpu=False)
    print(json.dumps({
        "generated_at_pt": data["generated_at_pt"],
        "max_elapsed_hours": data["max_elapsed_hours"],
        "gpu": data["gpu"],
        "youtube_models": {k: v["latest"] for k, v in data["youtube"]["models"].items()},
        "agents_summary": {
            k: {
                "turns": f"{v['turns_total']} ({v['turns_completed']}ok/{v['turns_failed']}f/{v['turns_running']}r)",
                "cost_usd": v["total_cost_usd"],
                "time_min": v["total_time_minutes"],
                "tool_calls": v["total_tool_calls"],
                "tokens": v["tokens"],
                "gpu_min": v["gpu"]["total_minutes"],
            }
            for k, v in data["agents"].items()
        },
    }, indent=2))
