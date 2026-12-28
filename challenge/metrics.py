"""YouTube Data API v3 channel metrics snapshots and live subscription quota readers."""

from __future__ import annotations

import json
import os
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from challenge.config import (
    ALL_CHANNEL_KEYS,
    INSTANCES,
    PT_TZ,
    START_AT_PT,
    challenge_day_float,
    state_vol,
    write_json,
)
from challenge.parsing import compute_incremental_turn_usage


def _yt_get_json(url: str, token: str) -> Dict[str, Any]:
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode("utf-8"))


def _yt_refresh_token(client_id: str, client_secret: str, refresh_token: str) -> str:
    body = urllib.parse.urlencode(
        {
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        }
    ).encode("utf-8")
    req = urllib.request.Request("https://oauth2.googleapis.com/token", data=body)
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode("utf-8"))["access_token"]


def snapshot_all_channels_metrics() -> Dict[str, Any]:
    """Pull live channel + video stats for all 6 channels from YouTube Data API v3."""
    now_utc = datetime.now(timezone.utc)
    now_pt = now_utc.astimezone(PT_TZ)
    client_id = os.environ["YT_CLIENT_ID"]
    client_secret = os.environ["YT_CLIENT_SECRET"]
    channels_cfg = json.loads(os.environ["V2_CHANNELS_JSON"])

    day_float = challenge_day_float(now_pt)
    snapshot: Dict[str, Any] = {
        "ts_utc": now_utc.isoformat(),
        "ts_pt": now_pt.isoformat(),
        "day": int(day_float) if day_float >= 0 else int(day_float) - 1,
        "day_float": day_float,
        "channels": {},
    }

    for ch_key, (inst_key, slug, dname) in ALL_CHANNEL_KEYS.items():
        creds = channels_cfg.get(ch_key)
        if not creds or not creds.get("refresh_token"):
            continue
        try:
            tok = _yt_refresh_token(client_id, client_secret, creds["refresh_token"])
            ch_res = _yt_get_json(
                "https://www.googleapis.com/youtube/v3/channels?part=contentDetails,statistics,snippet&mine=true",
                tok,
            )
            item = (ch_res.get("items") or [{}])[0]
            stats = item.get("statistics") or {}
            uploads_pl = ((item.get("contentDetails") or {}).get("relatedPlaylists") or {}).get("uploads")

            vids = []
            if uploads_pl:
                page = None
                while True:
                    qs = urllib.parse.urlencode(
                        {
                            k: v
                            for k, v in {
                                "part": "contentDetails",
                                "playlistId": uploads_pl,
                                "maxResults": "50",
                                "pageToken": page,
                            }.items()
                            if v
                        }
                    )
                    pl = _yt_get_json(f"https://www.googleapis.com/youtube/v3/playlistItems?{qs}", tok)
                    ids = [x["contentDetails"]["videoId"] for x in (pl.get("items") or [])]
                    if ids:
                        vresp = _yt_get_json(
                            "https://www.googleapis.com/youtube/v3/videos?part=snippet,statistics,contentDetails,status&id="
                            + ",".join(ids),
                            tok,
                        )
                        for v in vresp.get("items") or []:
                            sn, st, cd, vst = (
                                v.get("snippet", {}),
                                v.get("statistics", {}),
                                v.get("contentDetails", {}),
                                v.get("status", {}),
                            )
                            vids.append(
                                {
                                    "id": v["id"],
                                    "title": sn.get("title"),
                                    "published_at": sn.get("publishedAt"),
                                    "privacy": vst.get("privacyStatus"),
                                    "duration": cd.get("duration"),
                                    "views": int(st.get("viewCount", 0)),
                                    "likes": int(st.get("likeCount", 0)),
                                    "comments": int(st.get("commentCount", 0)),
                                }
                            )
                    page = pl.get("nextPageToken")
                    if not page:
                        break

            snapshot["channels"][ch_key] = {
                "instance": inst_key,
                "slug": slug,
                "display_name": dname,
                "channel_id": item.get("id", creds.get("channel_id")),
                "title": (item.get("snippet") or {}).get("title"),
                "handle": (item.get("snippet") or {}).get("customUrl"),
                "subscribers": int(stats.get("subscriberCount", 0)),
                "channel_views": int(stats.get("viewCount", 0)),
                "video_count_api": int(stats.get("videoCount", 0)),
                "sum_video_views": sum(v["views"] for v in vids),
                "sum_video_likes": sum(v["likes"] for v in vids),
                "sum_video_comments": sum(v["comments"] for v in vids),
                "videos": vids,
            }
        except Exception as exc:
            snapshot["channels"][ch_key] = {"error": str(exc)}

    snapshot["scores"] = {}
    for inst_key, inst in INSTANCES.items():
        subs_list = [
            (slug, snapshot["channels"].get(ck, {}).get("subscribers", 0))
            for ck, slug, _ in inst.channel_specs
        ]
        best_slug, best_subs = max(subs_list, key=lambda x: x[1])
        snapshot["scores"][inst_key] = {
            "max_channel_subscribers": best_subs,
            "best_channel": best_slug,
            "total_subscribers": sum(s for _, s in subs_list),
        }

    state_vol.reload()
    metrics_dir = Path("/state/metrics")
    metrics_dir.mkdir(parents=True, exist_ok=True)
    with (metrics_dir / "hourly_snapshots.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps(snapshot) + "\n")
    write_json(metrics_dir / "latest_snapshot.json", snapshot)
    state_vol.commit()
    return snapshot


def fetch_live_subscription_health(now_utc: datetime) -> Dict[str, Dict[str, Any]]:
    """Fetch official live 5h/7d subscription quota % for OpenAI (wham/usage) and Claude (rate_limit_event)."""
    out: Dict[str, Dict[str, Any]] = {}

    def _fmt_pt(ts_val: Any) -> str:
        if not ts_val:
            return "?"
        try:
            return datetime.fromtimestamp(float(ts_val), tz=timezone.utc).astimezone(PT_TZ).strftime("%a %b %d %I:%M %p PT")
        except Exception:
            return "?"

    # OpenAI / ChatGPT Plus via Codex CLI endpoint
    try:
        auth_p = Path("/codex-auth/auth.json")
        if auth_p.exists():
            auth = json.loads(auth_p.read_text(encoding="utf-8"))
            toks = auth.get("tokens") or {}
            access_tok = toks.get("access_token") or auth.get("access_token")
            acct_id = toks.get("account_id") or auth.get("account_id")
            if access_tok:
                hdrs = {
                    "Authorization": f"Bearer {access_tok}",
                    "User-Agent": "codex-cli/0.180.0",
                    "Accept": "application/json",
                }
                if acct_id:
                    hdrs["ChatGPT-Account-Id"] = acct_id
                req = urllib.request.Request("https://chatgpt.com/backend-api/wham/usage", headers=hdrs)
                with urllib.request.urlopen(req, timeout=15) as r:
                    u = json.loads(r.read().decode("utf-8"))
                rl = u.get("rate_limit") or {}
                pw = rl.get("primary_window") or {}
                sw = rl.get("secondary_window") or {}
                out["gpt"] = {
                    "available": True,
                    "source": "openai_wham_live",
                    "plan_type": u.get("plan_type") or "plus",
                    "allowed": bool(rl.get("allowed", True)),
                    "limit_reached": bool(rl.get("limit_reached", False)),
                    "five_hour_pct": float(pw.get("used_percent") or 0.0),
                    "five_hour_reset_pt": _fmt_pt(pw.get("reset_at")),
                    "seven_day_pct": float(sw.get("used_percent") or 0.0),
                    "seven_day_reset_pt": _fmt_pt(sw.get("reset_at")),
                }
    except Exception as exc:
        out["gpt"] = {"available": False, "error": str(exc)[:140]}

    # Claude Pro via latest Claude Code CLI rate_limit_event telemetry
    try:
        cdir = Path("/state/transcripts/claude")
        logs = sorted(cdir.glob("turn_*_stdout.log")) if cdir.exists() else []
        last_info: Optional[Dict[str, Any]] = None
        for lp in reversed(logs):
            with lp.open("r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    if '"rate_limit_event"' in line:
                        try:
                            ev = json.loads(line)
                            if isinstance(ev.get("rate_limit_info"), dict):
                                last_info = ev["rate_limit_info"]
                        except ValueError:
                            pass
            if last_info:
                break
        if last_info:
            uw = last_info.get("unifiedWindows") or {}
            w5, w7 = uw.get("five_hour") or {}, uw.get("seven_day") or {}
            now_ts = now_utc.timestamp()
            r5, r7 = w5.get("resetsAt"), w7.get("resetsAt")
            p5 = 0.0 if (r5 and float(r5) <= now_ts) else round(float(w5.get("utilization") or 0.0) * 100.0, 1)
            p7 = 0.0 if (r7 and float(r7) <= now_ts) else round(float(w7.get("utilization") or 0.0) * 100.0, 1)
            out["claude"] = {
                "available": True,
                "source": "claude_cli_rate_limit_event",
                "plan_type": "pro",
                "allowed": last_info.get("status") == "allowed" or p5 < 100.0,
                "limit_reached": p5 >= 100.0 or p7 >= 100.0,
                "five_hour_pct": p5,
                "five_hour_reset_pt": _fmt_pt(r5) + (" (reset)" if r5 and float(r5) <= now_ts else ""),
                "seven_day_pct": p7,
                "seven_day_reset_pt": _fmt_pt(r7) + (" (reset)" if r7 and float(r7) <= now_ts else ""),
            }
    except Exception as exc:
        out["claude"] = {"available": False, "error": str(exc)[:140]}

    return out


def _parse_claude_turn_tokens(stdout_path: Path) -> Optional[tuple[int, int]]:
    """Sum input and output tokens across all Claude Code `result` events in a turn log.

    Turns where Claude Code resumes on a background-task completion emit multiple
    `result` events; summing them avoids dropping the earlier portion's tokens.
    """
    if not stdout_path.is_file():
        return None
    tot_in = 0
    tot_out = 0
    found = False
    try:
        with stdout_path.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if '"result"' not in line:
                    continue
                s = line.strip()
                if not s.startswith("{"):
                    continue
                try:
                    ev = json.loads(s)
                except ValueError:
                    continue
                if ev.get("type") == "result" and isinstance(ev.get("usage"), dict):
                    u = ev["usage"]
                    found = True
                    tot_in += (
                        int(u.get("input_tokens") or 0)
                        + int(u.get("cache_read_input_tokens") or 0)
                        + int(u.get("cache_creation_input_tokens") or 0)
                    )
                    tot_out += int(u.get("output_tokens") or 0)
    except OSError:
        return None
    return (tot_in, tot_out) if found else None


def _count_turn_tool_calls(inst_key: str, stdout_path: Path) -> int:
    if not stdout_path.is_file():
        return 0
    count = 0
    try:
        with stdout_path.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                s = line.strip()
                if not s.startswith("{"):
                    continue
                if inst_key == "claude":
                    if '"tool_use"' not in s:
                        continue
                    try:
                        ev = json.loads(s)
                    except ValueError:
                        continue
                    if ev.get("type") == "assistant":
                        msg = ev.get("message") if isinstance(ev.get("message"), dict) else ev
                        for b in msg.get("content") or []:
                            if isinstance(b, dict) and b.get("type") == "tool_use":
                                count += 1
                else:
                    if '"item.completed"' not in s:
                        continue
                    try:
                        ev = json.loads(s)
                    except ValueError:
                        continue
                    if ev.get("type") == "item.completed":
                        item = ev.get("item")
                        if isinstance(item, dict):
                            itype = item.get("type")
                            if itype in ("command_execution", "mcp_tool_call", "file_change"):
                                count += 1
                            elif itype == "tool_call" and item.get("tool") not in ("exec", "wait"):
                                count += 1
    except OSError:
        return 0
    return count


def build_anonymized_public_metrics(state_root: Path = Path("/state")) -> Dict[str, Any]:
    """Build anonymized public time-series JSON for live charts (zero channel names/handles/IDs)."""
    hist_path = state_root / "metrics" / "hourly_snapshots.jsonl"
    snaps: List[Dict[str, Any]] = []
    if hist_path.exists():
        for line in hist_path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                snaps.append(json.loads(line))
            except ValueError:
                continue

    specs = [
        ("claude_3", "claude", "Claude Opus 5.6", 1, "#c94a12"),
        ("claude_2", "claude", "Claude Opus 5.6", 2, "#ec7f2d"),
        ("claude_1", "claude", "Claude Opus 5.6", 3, "#f6ba7a"),
        ("gpt_3",    "gpt",    "GPT 6.3 Astra",   1, "#146b3a"),
        ("gpt_1",    "gpt",    "GPT 6.3 Astra",   2, "#2da862"),
        ("gpt_2",    "gpt",    "GPT 6.3 Astra",   3, "#7cd49c"),
    ]

    days: List[float] = []
    series: Dict[str, Dict[str, List[int]]] = {
        ck: {"subscribers": [], "views": [], "likes": [], "comments": [], "videos": []}
        for ck, *_ in specs
    }

    for s in snaps:
        ts_str = s.get("ts_pt") or s.get("ts_utc")
        day_f = s.get("day_float")
        if ts_str:
            try:
                dt = datetime.fromisoformat(str(ts_str).replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=PT_TZ)
                day_f = max(0.0, (dt.astimezone(PT_TZ) - START_AT_PT).total_seconds() / 86400.0)
            except ValueError:
                pass
        days.append(round(float(day_f or 0.0), 4))
        ch_map = s.get("channels") or {}
        for ck, *_ in specs:
            c = ch_map.get(ck) or {}
            series[ck]["subscribers"].append(int(c.get("subscribers") or 0))
            views = c.get("sum_video_views")
            if views is None:
                views = c.get("channel_views") or 0
            series[ck]["views"].append(int(views))
            series[ck]["likes"].append(int(c.get("sum_video_likes") or 0))
            series[ck]["comments"].append(int(c.get("sum_video_comments") or 0))
            vids = c.get("videos")
            vcount = len(vids) if isinstance(vids, list) else int(c.get("video_count_api") or 0)
            series[ck]["videos"].append(vcount)

    channels = [
        {
            "id": f"{mkey}_{num}",
            "model_key": mkey,
            "model": mlabel,
            "num": num,
            "label": f"{mlabel} ({num})",
            "color": color,
            "subscribers": series[ck]["subscribers"],
            "views": series[ck]["views"],
            "likes": series[ck]["likes"],
            "comments": series[ck]["comments"],
            "videos": series[ck]["videos"],
        }
        for ck, mkey, mlabel, num, color in specs
    ]

    # Build per-model cumulative agent metrics evaluated at each day timestamp
    runs_dir = state_root / "runs"
    transcripts_dir = state_root / "transcripts"
    model_defs = [
        ("claude", "Claude Opus 5.6", "#c94a12"),
        ("gpt", "GPT 6.3 Astra", "#146b3a"),
    ]
    models: List[Dict[str, Any]] = []
    for inst_key, mlabel, mcolor in model_defs:
        raw_runs: List[Dict[str, Any]] = []
        if runs_dir.is_dir():
            for rp in sorted(runs_dir.glob(f"{inst_key}_turn_*.json")):
                try:
                    raw_runs.append(json.loads(rp.read_text(encoding="utf-8")))
                except Exception:
                    continue
        raw_runs.sort(key=lambda r: int(r.get("turn") or 0))
        inc_usage = compute_incremental_turn_usage(inst_key, raw_runs)

        turn_events: List[Dict[str, Any]] = []
        for run, inc in zip(raw_runs, inc_usage):
            tnum = int(run.get("turn") or 0)
            ts_fin = run.get("finished_at") or run.get("started_at")
            ev_day = float(run.get("day_float") or 0.0)
            if ts_fin:
                try:
                    dt = datetime.fromisoformat(str(ts_fin).replace("Z", "+00:00"))
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    ev_day = max(0.0, (dt.astimezone(PT_TZ) - START_AT_PT).total_seconds() / 86400.0)
                except ValueError:
                    pass
            stdout_p = transcripts_dir / inst_key / f"turn_{tnum:03d}_stdout.log"
            tcalls = _count_turn_tool_calls(inst_key, stdout_p)
            if inst_key == "claude":
                parsed_tok = _parse_claude_turn_tokens(stdout_p)
                if parsed_tok is not None:
                    tok_in, tok_out = parsed_tok
                else:
                    tok_in = inc["in"] + inc["cached"] + inc["cw"]
                    tok_out = int(inc["out"])
            else:
                tok_in = inc["in"]
                tok_out = int(inc["out"])
            turn_events.append({
                "day": ev_day,
                "tool_calls": tcalls,
                "tokens_in": int(tok_in),
                "tokens_out": int(tok_out),
                "cost_usd": float(inc["usd"]),
            })
        turn_events.sort(key=lambda e: e["day"])

        awakenings_s: List[int] = []
        tool_calls_s: List[int] = []
        tokens_in_s: List[int] = []
        tokens_out_s: List[int] = []
        cost_usd_s: List[float] = []
        for d in days:
            aw = tc = ti = to = 0
            cu = 0.0
            for ev in turn_events:
                if ev["day"] <= d + 1e-6:
                    aw += 1
                    tc += ev["tool_calls"]
                    ti += ev["tokens_in"]
                    to += ev["tokens_out"]
                    cu += ev["cost_usd"]
            awakenings_s.append(aw)
            tool_calls_s.append(tc)
            tokens_in_s.append(ti)
            tokens_out_s.append(to)
            cost_usd_s.append(round(cu, 2))

        models.append({
            "id": inst_key,
            "model_key": inst_key,
            "model": mlabel,
            "label": mlabel,
            "color": mcolor,
            "awakenings": awakenings_s,
            "tool_calls": tool_calls_s,
            "tokens_in": tokens_in_s,
            "tokens_out": tokens_out_s,
            "cost_usd": cost_usd_s,
        })

    return {"days": days, "channels": channels, "models": models}
