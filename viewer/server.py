#!/usr/bin/env python3
"""Live Stats Dashboard & Full-Length Transcript Viewer.

Usage:
  python -m viewer.server              # Start local server on http://127.0.0.1:8767
  python -m viewer.server --port 8767
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import re
import subprocess
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from viewer import stats as stats_mod

STATIC_DIR = Path(__file__).resolve().parent / "static"
STATE_VOL = "virality-v2-state"
MODAL_PROFILE = stats_mod.MODAL_PROFILE
STATE_DIR = stats_mod.STATE_DIR
TRANSCRIPTS_DIR = stats_mod.TRANSCRIPTS_DIR
RUNS_DIR = stats_mod.RUNS_DIR
SCHEDULES_DIR = stats_mod.SCHEDULES_DIR
METRICS_PATH = stats_mod.LATEST_SNAPSHOT_PATH

INSTANCES = [
    {
        "key": m["key"],
        "label": m["full_label"],
        "short": m["short"],
        "color": m["color"],
        "channels": [c["slug"] for c in m["channels"]],
    }
    for m in stats_mod.MODEL_SPECS
]

BASE64_RE = re.compile(r"[A-Za-z0-9+/]{500,}={0,2}")


def sanitize_base64_str(s: str) -> str:
    if len(s) < 500:
        return s
    return BASE64_RE.sub(lambda m: f"[base64 payload omitted, {len(m.group(0)) // 1024} KB]", s)


def sanitize_obj(obj: Any) -> Any:
    if isinstance(obj, str):
        return sanitize_base64_str(obj)
    if isinstance(obj, list):
        return [sanitize_obj(x) for x in obj]
    if isinstance(obj, dict):
        if obj.get("type") == "image" and isinstance(obj.get("source"), dict) and obj["source"].get("type") == "base64":
            data_len = len(str(obj["source"].get("data", "")))
            mt = obj["source"].get("media_type", "image")
            return {"type": "image", "omitted": f"[{mt} base64 omitted, {data_len // 1024} KB]"}
        if obj.get("type") == "image" and isinstance(obj.get("data"), str) and len(obj["data"]) > 500:
            mt = obj.get("mimeType") or obj.get("media_type") or "image"
            return {"type": "image", "omitted": f"[{mt} base64 omitted, {len(obj['data']) // 1024} KB]"}
        out = {}
        for k, v in obj.items():
            if k in ("data", "b64_json", "image_base64", "audio_base64") and isinstance(v, str) and len(v) > 500:
                out[k] = f"[base64 omitted, {len(v) // 1024} KB]"
            else:
                out[k] = sanitize_obj(v)
        return out
    return obj


def _summarize_tool_input(name: str, inp: Any) -> str:
    if isinstance(inp, dict):
        for k in ("command", "description", "file_path", "path", "pattern", "query", "url", "prompt"):
            if k in inp and isinstance(inp[k], str) and inp[k].strip():
                return inp[k].strip().replace("\n", " ")[:120]
        if "caption" in inp and isinstance(inp["caption"], dict) and inp["caption"].get("description"):
            return str(inp["caption"]["description"])[:120]
        return json.dumps(inp, ensure_ascii=False)[:120]
    return str(inp)[:120]


def _extract_content_text(content: Any) -> str:
    if isinstance(content, str):
        return sanitize_base64_str(content)
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, str):
                parts.append(sanitize_base64_str(item))
            elif isinstance(item, dict):
                if item.get("type") == "text":
                    parts.append(sanitize_base64_str(str(item.get("text", ""))))
                elif item.get("type") == "image":
                    s = sanitize_obj(item)
                    parts.append(s.get("omitted") or json.dumps(s, ensure_ascii=False))
                else:
                    parts.append(json.dumps(sanitize_obj(item), indent=2, ensure_ascii=False))
            else:
                parts.append(str(item))
        return "\n".join(parts)
    if isinstance(content, dict):
        return json.dumps(sanitize_obj(content), indent=2, ensure_ascii=False)
    return str(content or "")


def load_turn_meta(inst: str, turn_str: str) -> Dict[str, Any]:
    meta: Dict[str, Any] = {}
    for path in (RUNS_DIR / f"{inst}_turn_{turn_str}.json", TRANSCRIPTS_DIR / inst / f"turn_{turn_str}_meta.json"):
        if path.exists():
            try:
                meta.update(json.loads(path.read_text(encoding="utf-8")))
            except Exception:
                pass
    return meta


def parse_turn(inst: str, turn_num: int) -> Dict[str, Any]:
    turn_str = f"{turn_num:03d}"
    log_path = TRANSCRIPTS_DIR / inst / f"turn_{turn_str}_stdout.log"
    stderr_path = TRANSCRIPTS_DIR / inst / f"turn_{turn_str}_stderr.log"
    meta = load_turn_meta(inst, turn_str)

    events: List[Dict[str, Any]] = []
    model_id = meta.get("model_id") or inst
    has_prompt_event = False

    if meta.get("prompt"):
        events.append({"kind": "prompt", "text": meta["prompt"]})
        has_prompt_event = True

    raw_lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines() if log_path.exists() else []
    claude_tool_names: Dict[str, str] = {}

    for line in raw_lines:
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if not isinstance(d, dict):
            continue

        t = d.get("type")

        # Claude Code stream-json
        if t == "assistant":
            msg = d.get("message") or {}
            if msg.get("model") and (not model_id or model_id == inst):
                model_id = msg["model"]
            for c in msg.get("content") or []:
                if not isinstance(c, dict):
                    continue
                ct = c.get("type")
                if ct == "thinking" and (c.get("thinking") or "").strip():
                    events.append({"kind": "thinking", "text": c["thinking"]})
                elif ct == "text" and (c.get("text") or "").strip():
                    events.append({"kind": "response", "text": c["text"]})
                elif ct == "tool_use":
                    tid, name = c.get("id") or "", c.get("name") or "tool"
                    claude_tool_names[tid] = name
                    inp = sanitize_obj(c.get("input"))
                    events.append(
                        {
                            "kind": "tool_call",
                            "tool": name,
                            "summary": _summarize_tool_input(name, inp),
                            "body": json.dumps(inp, indent=2, ensure_ascii=False) if not isinstance(inp, str) else inp,
                        }
                    )
            continue

        if t == "user":
            msg = d.get("message") or {}
            content_items = msg.get("content") or []
            has_tool_result = any(isinstance(x, dict) and x.get("type") == "tool_result" for x in content_items)
            for c in content_items:
                if not isinstance(c, dict):
                    continue
                ct = c.get("type")
                if ct == "tool_result":
                    events.append(
                        {
                            "kind": "tool_result",
                            "tool": claude_tool_names.get(c.get("tool_use_id") or "", "tool"),
                            "is_error": bool(c.get("is_error")),
                            "body": _extract_content_text(c.get("content")),
                        }
                    )
                elif ct == "text" and (c.get("text") or "").strip():
                    txt = c["text"].strip()
                    if (has_tool_result or txt.startswith("[Image:")) and events and events[-1].get("kind") == "tool_result":
                        events[-1]["body"] = (events[-1].get("body") or "") + "\n" + txt
                    elif txt.startswith("[Image:"):
                        events.append({"kind": "tool_result", "tool": "Read", "is_error": False, "body": txt})
                    else:
                        events.append({"kind": "prompt", "text": c["text"]})
                        has_prompt_event = True
            continue

        if t == "result":
            res_text = d.get("result")
            if isinstance(res_text, str) and res_text.strip():
                last_resp = next((e["text"] for e in reversed(events) if e["kind"] == "response"), "")
                if res_text.strip() != last_resp.strip():
                    events.append({"kind": "response", "text": res_text})
            cost = d.get("total_cost_usd")
            dur_s = (d.get("duration_ms") / 1000.0) if d.get("duration_ms") else meta.get("duration_seconds")
            u = d.get("usage") or {}
            parts = []
            if dur_s:
                parts.append(f"duration: {int(dur_s // 60)}m {int(dur_s % 60)}s ({float(dur_s):.1f}s)")
            if cost is not None:
                parts.append(f"API-equiv cost: ${float(cost):.3f}")
            if isinstance(u, dict) and (u.get("output_tokens") or u.get("cache_read_input_tokens") or u.get("input_tokens")):
                in_t = int(u.get("input_tokens") or 0)
                cr_t = int(u.get("cache_read_input_tokens") or 0)
                cw_t = int(u.get("cache_creation_input_tokens") or 0)
                out_t = int(u.get("output_tokens") or 0)
                think_t = int((u.get("output_tokens_details") or {}).get("thinking_tokens") or 0)
                tok_str = f"input: {in_t + cr_t + cw_t:,} (cached: {cr_t:,}, cache_write: {cw_t:,}, new: {in_t:,}) · output: {out_t:,}"
                if think_t:
                    tok_str += f" (thinking: {think_t:,})"
                parts.append(tok_str)
            if parts:
                events.append({"kind": "meta", "text": "Turn completed — " + " · ".join(parts)})
            continue

        # Codex --json
        if t == "item.completed":
            it = d.get("item") or {}
            it_type = it.get("type")
            if it_type == "reasoning" and (it.get("text") or "").strip():
                events.append({"kind": "thinking", "text": it["text"]})
            elif it_type == "agent_message" and (it.get("text") or "").strip():
                events.append({"kind": "response", "text": it["text"]})
            elif it_type == "command_execution":
                cmd = it.get("command") or ""
                out = sanitize_base64_str(it.get("aggregated_output") or "")
                code = it.get("exit_code")
                events.append(
                    {
                        "kind": "tool_call",
                        "tool": f"shell (exit {code})" if code is not None else "shell",
                        "summary": cmd.replace("\n", " ")[:120],
                        "body": f"$ {cmd}\n\n{out}".strip(),
                        "is_error": code not in (None, 0),
                    }
                )
            elif it_type == "web_search":
                q = it.get("query") or ""
                body_parts = []
                if it.get("action"):
                    body_parts.append("Action: " + json.dumps(it["action"], ensure_ascii=False))
                if it.get("results"):
                    body_parts.append("Results:\n" + json.dumps(sanitize_obj(it["results"]), indent=2, ensure_ascii=False))
                events.append({"kind": "tool_call", "tool": "web_search", "summary": q[:120], "body": "\n\n".join(body_parts) or q})
            elif it_type == "file_change":
                changes = it.get("changes") or []
                summary = ", ".join(f"{c.get('kind', '')} {c.get('path', '')}".strip() for c in changes)[:120]
                events.append({"kind": "tool_call", "tool": "file_change", "summary": summary, "body": json.dumps(sanitize_obj(changes), indent=2, ensure_ascii=False)})
            elif it_type == "mcp_tool_call":
                tname = f"{it.get('server', 'mcp')}.{it.get('tool', 'call')}"
                args, res, err = sanitize_obj(it.get("arguments")), sanitize_obj(it.get("result")), it.get("error")
                body = "Arguments:\n" + json.dumps(args, indent=2, ensure_ascii=False)
                if res is not None:
                    body += "\n\nResult:\n" + _extract_content_text(res.get("content") if isinstance(res, dict) else res)
                if err:
                    body += "\n\nError:\n" + json.dumps(err, indent=2, ensure_ascii=False)
                events.append({"kind": "tool_call", "tool": tname, "summary": _summarize_tool_input(tname, args), "body": body, "is_error": bool(err)})
            elif it_type == "tool_call":
                tname = str(it.get("name") or it.get("tool") or "tool_call")
                args = sanitize_obj(it.get("arguments") if "arguments" in it else it.get("input"))
                res = sanitize_obj(it.get("result") if "result" in it else it.get("output"))
                err = it.get("error")
                body = "Arguments:\n" + (json.dumps(args, indent=2, ensure_ascii=False) if not isinstance(args, str) else args)
                if res is not None:
                    body += "\n\nResult:\n" + _extract_content_text(res)
                if err:
                    body += "\n\nError:\n" + json.dumps(err, indent=2, ensure_ascii=False)
                events.append({"kind": "tool_call", "tool": tname, "summary": _summarize_tool_input(tname, args), "body": body, "is_error": bool(err)})
            continue

        if t == "turn.completed":
            u = d.get("usage") or {}
            parts = []
            dur_s = meta.get("duration_seconds")
            if dur_s:
                parts.append(f"duration: {int(dur_s // 60)}m {int(dur_s % 60)}s ({float(dur_s):.1f}s)")
            if u:
                cur_in = int(u.get("input_tokens") or 0)
                cur_ca = int(u.get("cached_input_tokens") or 0)
                cur_ou = int(u.get("output_tokens") or 0)
                cur_re = int(u.get("reasoning_output_tokens") or 0)
                prev_u: Dict[str, int] = {}
                if inst == "gpt" and turn_num > 0:
                    for prev_tn in range(turn_num - 1, -1, -1):
                        pm = load_turn_meta(inst, f"{prev_tn:03d}")
                        pu = pm.get("usage") if isinstance(pm.get("usage"), dict) else {}
                        if pm.get("status") == "completed" and (int(pu.get("input_tokens") or 0) > 0 or int(pu.get("output_tokens") or 0) > 0):
                            prev_u = {"in": int(pu.get("input_tokens") or 0), "ca": int(pu.get("cached_tokens") or 0), "ou": int(pu.get("output_tokens") or 0)}
                            break
                same_sess = bool(prev_u) and cur_in >= prev_u.get("in", 0) and cur_ou >= prev_u.get("ou", 0)
                d_in = max(0, cur_in - prev_u["in"]) if same_sess else cur_in
                d_ca = max(0, cur_ca - prev_u["ca"]) if same_sess else cur_ca
                d_ou = max(0, cur_ou - prev_u["ou"]) if same_sess else cur_ou
                d_new = max(0, d_in - d_ca)
                d_cost = (d_new * 2.5 + d_ca * 0.25 + d_ou * 15.0) / 1_000_000.0
                parts.append(f"turn API-equiv: ${d_cost:.3f}")
                parts.append(f"this turn: +{d_in:,} in ({d_ca:,} cached, {d_new:,} new) · +{d_ou:,} out")
                if same_sess:
                    parts.append(f"thread cumulative: {cur_in:,} in ({cur_ca:,} cached) · {cur_ou:,} out (reasoning: {cur_re:,})")
                else:
                    parts.append(f"reasoning: {cur_re:,}")
            if parts:
                events.append({"kind": "meta", "text": "Turn completed — " + " · ".join(parts)})
            continue

    if not has_prompt_event:
        events.insert(0, {"kind": "prompt", "text": f"(Turn {turn_num} currently running — full prompt saves to meta.json when turn completes)"})
    if stderr_path.exists():
        err_txt = stderr_path.read_text(encoding="utf-8", errors="replace").strip()
        if err_txt:
            events.append({"kind": "tool_result", "tool": "stderr", "is_error": True, "body": err_txt})
    if meta.get("error"):
        events.append({"kind": "meta", "text": f"Run error: {meta['error']}", "is_error": True})

    ns = meta.get("next_schedule") or {}
    if ns.get("next_wakeup_pt"):
        npt = str(ns["next_wakeup_pt"]).replace("T", " ")[:16]
        rsn = (ns.get("reason") or "").strip()
        events.append({"kind": "meta", "text": f"Next wakeup scheduled: {npt} PT [{ns.get('source') or ''}]" + (f" — {rsn}" if rsn else "")})

    return {
        "instance": inst,
        "turn": turn_num,
        "model_id": model_id,
        "status": meta.get("status", "running" if log_path.exists() else "unknown"),
        "started_at": meta.get("started_at_pt") or meta.get("started_at", ""),
        "finished_at": meta.get("finished_at", ""),
        "duration_seconds": meta.get("duration_seconds") or meta.get("elapsed_seconds"),
        "heartbeat": meta.get("last_heartbeat_at", ""),
        "next_schedule": meta.get("next_schedule"),
        "counts": {
            "responses": sum(1 for e in events if e["kind"] == "response"),
            "thinking": sum(1 for e in events if e["kind"] == "thinking"),
            "tools": sum(1 for e in events if e["kind"] == "tool_call"),
        },
        "events": events,
    }


class LiveTranscriptStore:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sync_lock = threading.Lock()
        self._cache: Dict[Tuple[str, int], Tuple[Tuple[float, int, float], Dict[str, Any]]] = {}
        self.last_sync_at: float = 0.0

    def _file_sig(self, inst: str, turn_num: int) -> Tuple[float, int, float]:
        ts = f"{turn_num:03d}"
        lp = TRANSCRIPTS_DIR / inst / f"turn_{ts}_stdout.log"
        mp = TRANSCRIPTS_DIR / inst / f"turn_{ts}_meta.json"
        rp = RUNS_DIR / f"{inst}_turn_{ts}.json"
        lm = lp.stat().st_mtime if lp.exists() else 0.0
        ls = lp.stat().st_size if lp.exists() else 0
        mm = max(mp.stat().st_mtime if mp.exists() else 0.0, rp.stat().st_mtime if rp.exists() else 0.0)
        return (lm, ls, mm)

    def discover_turns(self, inst: str) -> List[int]:
        nums = set()
        tdir = TRANSCRIPTS_DIR / inst
        if tdir.exists():
            for p in tdir.glob("turn_*_stdout.log"):
                if m := re.match(r"turn_(\d+)_stdout\.log$", p.name):
                    nums.add(int(m.group(1)))
        if RUNS_DIR.exists():
            for p in RUNS_DIR.glob(f"{inst}_turn_*.json"):
                if m := re.match(rf"{re.escape(inst)}_turn_(\d+)\.json$", p.name):
                    nums.add(int(m.group(1)))
        return sorted(nums)

    def get_turn(self, inst: str, turn_num: int) -> Dict[str, Any]:
        sig = self._file_sig(inst, turn_num)
        key = (inst, turn_num)
        with self._lock:
            cached = self._cache.get(key)
            if cached and cached[0] == sig:
                return cached[1]
        parsed = parse_turn(inst, turn_num)
        with self._lock:
            self._cache[key] = (sig, parsed)
        return parsed

    def sync_from_modal(self) -> Dict[str, Any]:
        """Incremental 8-thread sync against Modal Volume + parallel GPU Dict fetch."""
        with self._sync_lock:
            t0 = time.time()
            STATE_DIR.mkdir(parents=True, exist_ok=True)
            for sub in ("runs", "schedules", "metrics", "transcripts"):
                (STATE_DIR / sub).mkdir(parents=True, exist_ok=True)

            if MODAL_PROFILE:
                os.environ.setdefault("MODAL_PROFILE", MODAL_PROFILE)

            errors: List[str] = []
            downloaded_files = skipped_files = downloaded_bytes = 0
            gpu: Dict[str, Any] = {"available": False}

            try:
                import modal  # type: ignore

                manifest_path = STATE_DIR / ".sync_manifest.json"
                manifest: Dict[str, Dict[str, Any]] = {}
                if manifest_path.exists():
                    try:
                        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                    except Exception:
                        manifest = {}

                vol = modal.Volume.from_name(STATE_VOL)
                wanted = ("runs/", "schedules/", "metrics/", "transcripts/")

                with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
                    gpu_fut = pool.submit(stats_mod.fetch_gpu_usage, True, 12)
                    remote_entries = list(vol.listdir("/", recursive=True))

                    to_download: List[Tuple[str, int, int]] = []
                    remote_set = set()
                    for e in remote_entries:
                        if int(getattr(e, "type", 0)) != 1:
                            continue
                        rel = str(e.path).lstrip("/")
                        if not rel.startswith(wanted):
                            continue
                        remote_set.add(rel)
                        r_size = int(getattr(e, "size", 0) or 0)
                        r_mtime = int(getattr(e, "mtime", 0) or 0)
                        local_p = STATE_DIR / rel
                        prev = manifest.get(rel)
                        if prev and prev.get("size") == r_size and prev.get("mtime") == r_mtime and local_p.exists() and local_p.stat().st_size == r_size:
                            skipped_files += 1
                            continue
                        to_download.append((rel, r_size, r_mtime))

                    def _dl_one(item: Tuple[str, int, int]) -> Tuple[str, int, int, int]:
                        rel, r_size, r_mtime = item
                        local_p = STATE_DIR / rel
                        local_p.parent.mkdir(parents=True, exist_ok=True)
                        tmp_p = local_p.with_suffix(local_p.suffix + ".sync.tmp")
                        nbytes = 0
                        with tmp_p.open("wb") as f:
                            for chunk in vol.read_file("/" + rel):
                                f.write(chunk)
                                nbytes += len(chunk)
                        os.replace(tmp_p, local_p)
                        return rel, nbytes, r_size, r_mtime

                    for fut in concurrent.futures.as_completed([pool.submit(_dl_one, it) for it in to_download]):
                        try:
                            rel, nbytes, r_size, r_mtime = fut.result()
                            manifest[rel] = {"size": r_size, "mtime": r_mtime}
                            downloaded_files += 1
                            downloaded_bytes += nbytes
                        except Exception as exc:
                            errors.append(str(exc)[:120])

                    for rel in list(manifest):
                        if rel not in remote_set:
                            manifest.pop(rel, None)
                            lp = STATE_DIR / rel
                            if lp.exists() and lp.name not in ("gpu_usage_cache.json", ".sync_manifest.json"):
                                lp.unlink(missing_ok=True)

                    tmp_m = manifest_path.with_suffix(".json.tmp")
                    tmp_m.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
                    os.replace(tmp_m, manifest_path)
                    gpu = gpu_fut.result()

            except ImportError:
                profile_args = ["--profile", MODAL_PROFILE] if MODAL_PROFILE else []
                for sub in ("runs", "schedules", "metrics", "transcripts"):
                    p = subprocess.run(
                        ["modal", "volume", "get", *profile_args, "--force", STATE_VOL, f"/{sub}", str(STATE_DIR)],
                        capture_output=True,
                        text=True,
                        timeout=90,
                    )
                    if p.returncode != 0 and "not found" not in (p.stderr or "").lower():
                        errors.append(f"{sub}: {(p.stderr or '').strip()[:120]}")
                gpu = stats_mod.fetch_gpu_usage(refresh=True, timeout_s=12)
            except Exception as exc:
                errors.append(str(exc)[:160])

            self.last_sync_at = time.time()
            return {
                "ok": len(errors) == 0,
                "gpu_ok": bool(gpu.get("available")),
                "downloaded_files": downloaded_files,
                "skipped_files": skipped_files,
                "downloaded_kb": round(downloaded_bytes / 1024.0, 1),
                "elapsed_s": round(time.time() - t0, 2),
                "errors": errors,
                "synced_at": time.strftime("%H:%M:%S"),
            }

    def get_stats(self, refresh_gpu: bool = False) -> Dict[str, Any]:
        payload = stats_mod.compute_all_stats(refresh_gpu=refresh_gpu)
        payload["last_sync_at"] = time.strftime("%H:%M:%S", time.localtime(self.last_sync_at)) if self.last_sync_at else ""
        return payload

    def list_index(self) -> Dict[str, Any]:
        snap = {}
        if METRICS_PATH.exists():
            try:
                snap = json.loads(METRICS_PATH.read_text(encoding="utf-8"))
            except Exception:
                pass

        out_insts = []
        for info in INSTANCES:
            ik = info["key"]
            turns = [
                {
                    "turn": tn,
                    "model_id": parsed["model_id"],
                    "status": parsed["status"],
                    "started_at": parsed["started_at"],
                    "duration_seconds": parsed["duration_seconds"],
                    "counts": parsed["counts"],
                }
                for tn in self.discover_turns(ik)
                for parsed in (self.get_turn(ik, tn),)
            ]
            sched = None
            sp = SCHEDULES_DIR / f"{ik}.json"
            if sp.exists():
                try:
                    sched = json.loads(sp.read_text(encoding="utf-8"))
                except Exception:
                    pass
            ch_snap = [
                {"slug": c.get("slug", ck), "subs": c.get("subscribers", 0), "views": c.get("sum_video_views", 0), "vids": len(c.get("videos") or [])}
                for ck, c in (snap.get("channels") or {}).items()
                if isinstance(c, dict) and c.get("instance") == ik
            ]
            out_insts.append({**info, "turns": turns, "schedule": sched, "channel_stats": ch_snap})
        return {
            "instances": out_insts,
            "snapshot_pt": snap.get("ts_pt", ""),
            "last_sync_at": time.strftime("%H:%M:%S", time.localtime(self.last_sync_at)) if self.last_sync_at else "",
        }

    def search(self, inst: str, query: str) -> List[Dict[str, Any]]:
        q = query.strip().lower()
        if not q:
            return []
        hits = []
        for tn in self.discover_turns(inst):
            parsed = self.get_turn(inst, tn)
            turn_hits = 0
            snippet = ""
            for ev in parsed["events"]:
                blob = ev.get("text") or ev.get("body") or ""
                idx = blob.lower().find(q)
                if idx != -1:
                    turn_hits += 1
                    if not snippet:
                        snippet = blob[max(0, idx - 60) : min(len(blob), idx + len(q) + 120)].replace("\n", " ")
            if turn_hits:
                hits.append({"turn": tn, "matches": turn_hits, "snippet": snippet})
        return hits


def make_handler(store: LiveTranscriptStore):
    static_types = {
        "/static/styles.css": ("styles.css", "text/css; charset=utf-8"),
        "/static/app.js": ("app.js", "application/javascript; charset=utf-8"),
    }

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            pass

        def _send(self, code: int, content_type: str, body: bytes) -> None:
            try:
                self.send_response(code)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def do_POST(self) -> None:
            if urllib.parse.urlparse(self.path).path == "/api/sync":
                self._send(200, "application/json", json.dumps(store.sync_from_modal()).encode("utf-8"))
                return
            self._send(404, "text/plain", b"Not found")

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(parsed.query)
            if parsed.path in ("/", "/index.html"):
                self._send(200, "text/html; charset=utf-8", (STATIC_DIR / "index.html").read_bytes())
                return
            if parsed.path in static_types:
                fname, ctype = static_types[parsed.path]
                self._send(200, ctype, (STATIC_DIR / fname).read_bytes())
                return
            if parsed.path == "/api/stats":
                refresh_gpu = (qs.get("refresh_gpu") or ["0"])[0] in ("1", "true", "yes")
                self._send(200, "application/json", json.dumps(store.get_stats(refresh_gpu=refresh_gpu)).encode("utf-8"))
                return
            if parsed.path == "/api/index":
                self._send(200, "application/json", json.dumps(store.list_index()).encode("utf-8"))
                return
            if parsed.path == "/api/turn":
                inst = (qs.get("instance") or ["claude"])[0]
                turn = int((qs.get("turn") or ["0"])[0])
                self._send(200, "application/json", json.dumps(store.get_turn(inst, turn)).encode("utf-8"))
                return
            if parsed.path == "/api/all":
                inst = (qs.get("instance") or ["claude"])[0]
                turns = [store.get_turn(inst, tn) for tn in store.discover_turns(inst)]
                self._send(200, "application/json", json.dumps({"instance": inst, "turns": turns}).encode("utf-8"))
                return
            if parsed.path == "/api/search":
                inst = (qs.get("instance") or ["claude"])[0]
                q = (qs.get("q") or [""])[0]
                self._send(200, "application/json", json.dumps({"hits": store.search(inst, q)}).encode("utf-8"))
                return
            self._send(404, "text/plain", b"Not found")

    return Handler


def main() -> None:
    parser = argparse.ArgumentParser(description="Serve live stats dashboard and transcript viewer.")
    parser.add_argument("--port", type=int, default=8767)
    args = parser.parse_args()

    store = LiveTranscriptStore()
    idx = store.list_index()
    summary = ", ".join(f"{i['key']}={len(i['turns'])}t" for i in idx["instances"])
    server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(store))
    print(f"Serving live stats dashboard & transcript viewer at http://127.0.0.1:{args.port} ({summary})", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
