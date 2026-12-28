"""Transcript parsing, rate-limit reset extraction, usage accounting, and scheduling."""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from challenge.config import (
    DEFAULT_FALLBACK_SLEEP_SECONDS,
    ERROR_RETRY_SLEEP_SECONDS,
    MAX_SLEEP_SECONDS,
    MIN_SLEEP_SECONDS,
    PT_TZ,
    RATE_LIMIT_RESET_BUFFER_SECONDS,
    RATE_LIMIT_RETRY_SLEEP_SECONDS,
)

RATE_LIMIT_MARKERS = (
    "hit your limit",
    "usage limit",
    "rate_limit_error",
    "rate limit",
    "out of extra usage",
    "too many requests",
    "overloaded_error",
    "quota exceeded",
    "usage quota",
    "reached your limit",
    "exceeded your current quota",
)

RATE_LIMIT_WEAK_MARKERS = (
    "resets ",
    "try again in ",
    "try again later",
    "http 429",
    "status 429",
    "error 429",
    "code 429",
)

_TZ_ALIASES = {
    "utc": timezone.utc,
    "gmt": timezone.utc,
    "z": timezone.utc,
    "pt": PT_TZ,
    "pst": PT_TZ,
    "pdt": PT_TZ,
    "america/los_angeles": PT_TZ,
    "et": ZoneInfo("America/New_York"),
    "est": ZoneInfo("America/New_York"),
    "edt": ZoneInfo("America/New_York"),
    "america/new_york": ZoneInfo("America/New_York"),
}


def _extract_snippet(raw_line: str) -> str:
    s = raw_line.strip()
    if s.startswith("{"):
        try:
            obj = json.loads(s)
            if isinstance(obj, dict):
                for key in ("result", "message", "error"):
                    val = obj.get(key)
                    if isinstance(val, str) and val.strip():
                        s = val.strip()
                        break
                    if isinstance(val, dict) and isinstance(val.get("message"), str):
                        s = val["message"].strip()
                        break
        except ValueError:
            pass
    return re.sub(r"\s+", " ", s)[:220]


def _clamp_reset(target: datetime, now_utc: datetime) -> datetime:
    return min(max(target, now_utc + timedelta(minutes=15)), now_utc + timedelta(seconds=MAX_SLEEP_SECONDS))


def parse_rate_limit_reset_utc(text: str, now_utc: datetime) -> Optional[datetime]:
    """Parse a reset timestamp from rate-limit text and add a +10m safety buffer."""
    m_rel = re.search(
        r"(?:try again|retry|wait|resets?)\s+in\s+"
        r"(?:(\d+(?:\.\d+)?)\s*(?:hours?|hrs?|h))?"
        r"(?:\s*(?:and\s+)?(\d+(?:\.\d+)?)\s*(?:minutes?|mins?|m))?",
        text,
        re.IGNORECASE,
    )
    if m_rel and (m_rel.group(1) or m_rel.group(2)):
        delta_s = float(m_rel.group(1) or 0.0) * 3600.0 + float(m_rel.group(2) or 0.0) * 60.0
        if delta_s > 0:
            return _clamp_reset(now_utc + timedelta(seconds=delta_s + RATE_LIMIT_RESET_BUFFER_SECONDS), now_utc)

    m_iso = re.search(
        r"resets?(?:\s+at)?\s+(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:\d{2})?)",
        text,
        re.IGNORECASE,
    )
    if m_iso:
        raw_iso = m_iso.group(1)
        if raw_iso.endswith("Z"):
            raw_iso = raw_iso[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(raw_iso)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            target = dt.astimezone(timezone.utc) + timedelta(seconds=RATE_LIMIT_RESET_BUFFER_SECONDS)
            if target > now_utc:
                return _clamp_reset(target, now_utc)
        except ValueError:
            pass

    m_clk = re.search(
        r"resets?(?:\s+at)?\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\s*"
        r"(?:\(?([A-Za-z_]+/[A-Za-z_]+|UTC|GMT|PST|PDT|PT|EST|EDT|ET)\)?)?",
        text,
        re.IGNORECASE,
    )
    if m_clk:
        hr = int(m_clk.group(1))
        mn = int(m_clk.group(2) or 0)
        ampm = (m_clk.group(3) or "").lower()
        tz_tok = (m_clk.group(4) or "").lower()
        if ampm == "pm" and hr < 12:
            hr += 12
        elif ampm == "am" and hr == 12:
            hr = 0
        if 0 <= hr <= 23 and 0 <= mn <= 59:
            tz = _TZ_ALIASES.get(tz_tok)
            if tz is None and "/" in tz_tok:
                try:
                    tz = ZoneInfo(m_clk.group(4))
                except Exception:
                    tz = PT_TZ
            tz = tz or PT_TZ
            now_local = now_utc.astimezone(tz)
            cand = now_local.replace(hour=hr, minute=mn, second=0, microsecond=0)
            if cand <= now_local:
                cand += timedelta(days=1)
            target = cand.astimezone(timezone.utc) + timedelta(seconds=RATE_LIMIT_RESET_BUFFER_SECONDS)
            return _clamp_reset(target, now_utc)

    return None


def detect_rate_limit(
    stdout: str,
    stderr: str,
    now_utc: Optional[datetime] = None,
    exit_code: Optional[int] = None,
) -> Tuple[bool, str, Optional[datetime]]:
    """Detect subscription usage/rate-limit exhaustion and return (hit, snippet, reset_utc)."""
    now = now_utc or datetime.now(timezone.utc)
    lines = stderr[-4000:].splitlines() + stdout[-8000:].splitlines()
    snippet = ""

    for line in reversed(lines):
        low = line.lower()
        if any(m in low for m in RATE_LIMIT_MARKERS):
            snippet = _extract_snippet(line)
            break

    if not snippet:
        for line in reversed(lines):
            low = line.lower()
            if any(m in low for m in RATE_LIMIT_WEAK_MARKERS):
                if (exit_code is not None and exit_code != 0) or any(
                    ctx in low for ctx in ("limit", "quota", "error", "usage", "429", "reset")
                ):
                    snippet = _extract_snippet(line)
                    break

    if not snippet:
        return False, "", None

    reset_utc = parse_rate_limit_reset_utc(snippet, now)
    if reset_utc is None:
        reset_utc = parse_rate_limit_reset_utc(stderr[-2000:] + "\n" + stdout[-2000:], now)
    return True, snippet, reset_utc


def estimate_api_equiv_usd(
    inst_key: str,
    input_tokens: int,
    cached_tokens: int,
    cache_creation_tokens: int,
    output_tokens: int,
    reported_cost_usd: Optional[float] = None,
) -> Tuple[float, str]:
    if reported_cost_usd is not None and reported_cost_usd > 0:
        return round(float(reported_cost_usd), 4), "cli_reported"
    if inst_key == "claude":
        usd = (
            max(0, input_tokens) * 15.0
            + max(0, cached_tokens) * 1.5
            + max(0, cache_creation_tokens) * 18.75
            + max(0, output_tokens) * 75.0
        ) / 1_000_000.0
    else:
        # GPT-6.3-Astra standard API pricing (<=272k context): $8/M input, $0.40/M cached, $40/M output
        uncached_in = max(0, input_tokens - cached_tokens)
        usd = (
            uncached_in * 8.0
            + max(0, cached_tokens) * 0.40
            + max(0, output_tokens) * 40.0
        ) / 1_000_000.0
    return round(usd, 4), "token_estimate"


def parse_agent_stdout(inst_key: str, stdout: str) -> Dict[str, Any]:
    """Parse Claude stream-json or Codex --json stdout for final message, usage, and CLI errors."""
    final_message = ""
    last_text = ""
    is_cli_error = False
    reported_cost_usd: Optional[float] = None

    res_in = res_out = res_cached = res_cw = 0
    has_result_usage = False
    sum_in = sum_out = sum_cached = sum_cw = 0

    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue

        ev_type = ev.get("type")
        if inst_key == "claude":
            if ev_type == "assistant":
                msg = ev.get("message") if isinstance(ev.get("message"), dict) else ev
                content = msg.get("content")
                if isinstance(content, list):
                    parts = [b["text"] for b in content if isinstance(b, dict) and b.get("type") == "text" and b.get("text")]
                    if parts:
                        last_text = "\n".join(parts).strip()
                elif isinstance(content, str) and content.strip():
                    last_text = content.strip()
                u = msg.get("usage")
                if isinstance(u, dict):
                    sum_in += int(u.get("input_tokens") or 0)
                    sum_out += int(u.get("output_tokens") or 0)
                    sum_cached += int(u.get("cache_read_input_tokens") or 0)
                    sum_cw += int(u.get("cache_creation_input_tokens") or 0)
            elif ev_type == "result":
                if ev.get("is_error"):
                    is_cli_error = True
                if isinstance(ev.get("result"), str) and ev["result"].strip():
                    final_message = ev["result"].strip()
                if isinstance(ev.get("total_cost_usd"), (int, float)):
                    reported_cost_usd = float(ev["total_cost_usd"])
                u = ev.get("usage")
                if isinstance(u, dict):
                    has_result_usage = True
                    res_in += int(u.get("input_tokens") or 0)
                    res_out += int(u.get("output_tokens") or 0)
                    res_cached += int(u.get("cache_read_input_tokens") or 0)
                    res_cw += int(u.get("cache_creation_input_tokens") or 0)
        else:
            if ev_type == "item.completed":
                item = ev.get("item")
                if isinstance(item, dict) and item.get("type") in ("agent_message", "assistant_message", "message"):
                    if isinstance(item.get("text"), str) and item["text"].strip():
                        last_text = item["text"].strip()
                    elif isinstance(item.get("content"), list):
                        parts = [c["text"] for c in item["content"] if isinstance(c, dict) and c.get("text")]
                        if parts:
                            last_text = "\n".join(parts).strip()
            elif ev_type == "turn.completed":
                u = ev.get("usage")
                if isinstance(u, dict):
                    sum_in += int(u.get("input_tokens") or 0)
                    sum_cached += int(u.get("cached_input_tokens") or u.get("cache_read_input_tokens") or 0)
                    sum_out += int(u.get("output_tokens") or 0)
            elif ev_type in ("error", "turn.failed"):
                is_cli_error = True
                err_val = ev.get("error")
                err_msg = ev.get("message") or (err_val.get("message") if isinstance(err_val, dict) else err_val)
                if isinstance(err_msg, str) and err_msg.strip() and not last_text:
                    last_text = f"[{ev_type}] {err_msg.strip()}"

    if not final_message:
        final_message = last_text

    in_tok, out_tok, cached_tok, cw_tok = (
        (res_in, res_out, res_cached, res_cw) if has_result_usage else (sum_in, sum_out, sum_cached, sum_cw)
    )
    api_usd, cost_source = estimate_api_equiv_usd(inst_key, in_tok, cached_tok, cw_tok, out_tok, reported_cost_usd)

    return {
        "final_message": final_message[:16000] if final_message else "",
        "is_cli_error": is_cli_error,
        "usage": {
            "input_tokens": in_tok,
            "output_tokens": out_tok,
            "cached_tokens": cached_tok,
            "cache_creation_tokens": cw_tok,
            "api_equiv_usd": api_usd,
            "cost_source": cost_source,
        },
    }


def compute_incremental_turn_usage(inst_key: str, sorted_runs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Compute session-deduplicated per-turn incremental tokens and API-equiv USD."""
    results: List[Dict[str, Any]] = []
    gpt_prev = {"in": 0, "cached": 0, "cw": 0, "out": 0}
    claude_prev_cost = 0.0

    for run in sorted_runs:
        u = run.get("usage") or {}
        raw_in = int(u.get("input_tokens") or 0)
        raw_ca = int(u.get("cached_tokens") or 0)
        raw_cw = int(u.get("cache_creation_tokens") or 0)
        raw_ou = int(u.get("output_tokens") or 0)
        raw_usd = float(u.get("api_equiv_usd") or 0.0)
        resuming = bool(run.get("resuming_existing"))
        tn = int(run.get("turn") or 0)

        if inst_key == "gpt":
            if raw_in > 0 or raw_ou > 0:
                same_sess = (
                    (resuming or tn > 0)
                    and raw_in >= gpt_prev["in"]
                    and raw_ou >= gpt_prev["out"]
                    and (gpt_prev["in"] > 0 or gpt_prev["out"] > 0)
                )
                d_in = max(0, raw_in - gpt_prev["in"]) if same_sess else raw_in
                d_ca = max(0, raw_ca - gpt_prev["cached"]) if same_sess else raw_ca
                d_cw = max(0, raw_cw - gpt_prev["cw"]) if same_sess else raw_cw
                d_ou = max(0, raw_ou - gpt_prev["out"]) if same_sess else raw_ou
                if run.get("status") == "completed":
                    gpt_prev = {"in": raw_in, "cached": raw_ca, "cw": raw_cw, "out": raw_ou}
                d_usd, _ = estimate_api_equiv_usd("gpt", d_in, d_ca, d_cw, d_ou)
            else:
                d_in = d_ca = d_cw = d_ou = 0
                d_usd = 0.0
        else:
            d_in, d_ca, d_cw, d_ou = raw_in, raw_ca, raw_cw, raw_ou
            if u.get("cost_source") == "cli_reported" and raw_usd > 0:
                d_usd = max(0.0, raw_usd - claude_prev_cost) if (resuming and raw_usd >= claude_prev_cost) else raw_usd
                if run.get("status") == "completed":
                    claude_prev_cost = raw_usd
            else:
                d_usd = raw_usd

        results.append({"in": d_in, "cached": d_ca, "cw": d_cw, "out": d_ou, "usd": d_usd})
    return results


def _detect_non_rl_error(exit_code: Optional[int], had_exception: bool, stdout: str, stderr: str) -> Tuple[bool, str]:
    if had_exception:
        return True, "auto-retry after error/rate-limit (sandbox/orchestrator exception)"
    if exit_code is not None and exit_code != 0:
        return True, f"auto-retry after error/rate-limit (exit_code={exit_code})"
    tail = (stdout[-4000:] + "\n" + stderr[-4000:]).lower()
    for marker in ("authentication_error", '"is_error":true', '"is_error": true'):
        if marker in tail:
            return True, f"auto-retry after error/rate-limit (detected {marker!r})"
    return False, "default 24h fallback"


def compute_next_schedule(
    instance_key: str,
    turn: int,
    turn_started_utc: datetime,
    now_utc: datetime,
    prev_ws_scheduled_at: Optional[str],
    ws_wakeup_raw: Optional[str],
    exit_code: Optional[int],
    had_exception: bool,
    stdout: str,
    stderr: str,
) -> Dict[str, Any]:
    """Resolve the next wakeup timestamp with [1h, 72h] bounds and rate-limit/error fallbacks."""
    turn_status = "completed" if (not had_exception and exit_code == 0) else "failed"
    rl_hit, rl_detail, rl_reset_utc = detect_rate_limit(stdout, stderr, now_utc=now_utc, exit_code=exit_code)
    agent_sched: Optional[Dict[str, Any]] = None

    if ws_wakeup_raw and ws_wakeup_raw.strip():
        try:
            cand = json.loads(ws_wakeup_raw)
            sched_at = str(cand.get("scheduled_at_utc") or "")
            nxt_raw = str(cand.get("next_wakeup_utc") or "")
            if nxt_raw and sched_at and sched_at != (prev_ws_scheduled_at or ""):
                sched_dt = datetime.fromisoformat(sched_at)
                if sched_dt >= turn_started_utc - timedelta(seconds=60):
                    nxt_dt = datetime.fromisoformat(nxt_raw).astimezone(timezone.utc)
                    min_dt = now_utc + timedelta(seconds=MIN_SLEEP_SECONDS)
                    max_dt = now_utc + timedelta(seconds=MAX_SLEEP_SECONDS)
                    clamped = cand.get("clamped")
                    if nxt_dt < min_dt:
                        nxt_dt, clamped = min_dt, "min_1h"
                    elif nxt_dt > max_dt:
                        nxt_dt, clamped = max_dt, "max_72h"
                    agent_sched = {
                        "instance": instance_key,
                        "last_turn": turn,
                        "next_turn": turn + 1,
                        "last_turn_status": turn_status,
                        "last_turn_finished_at_utc": now_utc.isoformat(),
                        "last_turn_finished_at_pt": now_utc.astimezone(PT_TZ).isoformat(),
                        "next_wakeup_utc": nxt_dt.isoformat(),
                        "next_wakeup_pt": nxt_dt.astimezone(PT_TZ).isoformat(),
                        "scheduled_at_utc": sched_at,
                        "source": "agent_schedule_next",
                        "reason": str(cand.get("reason") or "").strip(),
                        "clamped": clamped,
                        "last_turn_rate_limited": False,
                        "last_rate_limit_detail": "",
                    }
        except Exception:
            agent_sched = None

    if agent_sched is not None and not (rl_hit and turn_status == "failed"):
        return agent_sched

    if rl_hit:
        nxt_dt = rl_reset_utc or (now_utc + timedelta(seconds=RATE_LIMIT_RETRY_SLEEP_SECONDS))
        note = "parsed reset +10m buffer" if rl_reset_utc else "default +5h cooldown"
        return {
            "instance": instance_key,
            "last_turn": turn,
            "next_turn": turn + 1,
            "last_turn_status": "failed" if exit_code != 0 or had_exception else turn_status,
            "last_turn_finished_at_utc": now_utc.isoformat(),
            "last_turn_finished_at_pt": now_utc.astimezone(PT_TZ).isoformat(),
            "next_wakeup_utc": nxt_dt.isoformat(),
            "next_wakeup_pt": nxt_dt.astimezone(PT_TZ).isoformat(),
            "scheduled_at_utc": now_utc.isoformat(),
            "source": "auto_retry_rate_limit",
            "reason": f"auto-restart after subscription usage/rate limit ({note}): {rl_detail}",
            "clamped": None,
            "last_turn_rate_limited": True,
            "last_rate_limit_detail": rl_detail,
        }

    is_err, reason = _detect_non_rl_error(exit_code, had_exception, stdout, stderr)
    delta_s = ERROR_RETRY_SLEEP_SECONDS if is_err else DEFAULT_FALLBACK_SLEEP_SECONDS
    nxt_dt = now_utc + timedelta(seconds=delta_s)
    return {
        "instance": instance_key,
        "last_turn": turn,
        "next_turn": turn + 1,
        "last_turn_status": turn_status,
        "last_turn_finished_at_utc": now_utc.isoformat(),
        "last_turn_finished_at_pt": now_utc.astimezone(PT_TZ).isoformat(),
        "next_wakeup_utc": nxt_dt.isoformat(),
        "next_wakeup_pt": nxt_dt.astimezone(PT_TZ).isoformat(),
        "scheduled_at_utc": now_utc.isoformat(),
        "source": "fallback_4h_error" if is_err else "fallback_24h",
        "reason": reason,
        "clamped": None,
        "last_turn_rate_limited": False,
        "last_rate_limit_detail": "",
    }
