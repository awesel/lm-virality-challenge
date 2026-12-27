"""Alert emails and daily health digest formatting and SMTP/Resend delivery."""

from __future__ import annotations

import html as html_mod
import json
import os
import smtplib
import urllib.request
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from challenge.config import (
    INSTANCES,
    MAX_DAY,
    MODAL_CPU_HOURLY_USD,
    MODAL_L4_HOURLY_USD,
    MODAL_MONTHLY_FREE_USD,
    PT_TZ,
    challenge_day_float,
    state_vol,
)
from challenge.gpu import sum_gpu_usage_seconds
from challenge.metrics import fetch_live_subscription_health, snapshot_all_channels_metrics
from challenge.parsing import compute_incremental_turn_usage


def send_email(subject: str, text_body: str, html_body: Optional[str] = None) -> Dict[str, Any]:
    """Send an email via Resend API or Gmail SMTP; no-ops cleanly if unconfigured."""
    to_raw = os.environ.get("ALERT_TO_EMAIL", "").strip()
    if not to_raw:
        return {"sent": False, "reason": "no_recipient"}
    to_list = [addr.strip() for addr in to_raw.split(",") if addr.strip()]

    resend_key = os.environ.get("RESEND_API_KEY", "").strip()
    from_addr = os.environ.get("ALERT_FROM_EMAIL", "").strip()
    smtp_user = os.environ.get("SMTP_USER", "").strip()
    smtp_pass = os.environ.get("SMTP_APP_PASSWORD", "").strip()

    if resend_key:
        payload: Dict[str, Any] = {
            "from": from_addr or "LM Virality v2 <onboarding@resend.dev>",
            "to": to_list,
            "subject": subject,
            "text": text_body,
        }
        if html_body:
            payload["html"] = html_body
        req = urllib.request.Request(
            "https://api.resend.com/emails",
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {resend_key}",
                "Content-Type": "application/json",
                "User-Agent": "lm-virality-v2/2.0",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return {"sent": True, "provider": "resend", "response": r.read().decode("utf-8", errors="replace")[:500]}
        except Exception as exc:
            return {"sent": False, "provider": "resend", "error": str(exc)}

    if smtp_user and smtp_pass:
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = from_addr or smtp_user
        msg["To"] = ", ".join(to_list)
        msg.set_content(text_body)
        if html_body:
            msg.add_alternative(html_body, subtype="html")
        try:
            with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as s:
                s.login(smtp_user, smtp_pass)
                s.send_message(msg)
            return {"sent": True, "provider": "gmail_smtp"}
        except Exception as exc:
            return {"sent": False, "provider": "gmail_smtp", "error": str(exc)}

    return {"sent": False, "reason": "no_transport"}


def format_turn_alert_email(
    instance_key: str,
    turn: int,
    reasons: List[str],
    meta: Dict[str, Any],
    next_sched: Dict[str, Any],
    stderr: str,
) -> Tuple[str, str, str]:
    inst_label = INSTANCES[instance_key].display_name if instance_key in INSTANCES else instance_key
    subject = f"[LM Virality v2 ALERT] {inst_label} Turn {turn}: {', '.join(reasons)}"
    final_msg = (meta.get("final_message") or "").strip() or "(no final message captured)"
    stderr_tail = (stderr or "")[-2500:].strip() or "(empty)"
    usage = meta.get("usage") or {}

    text_body = "\n".join(
        [
            "LM Virality v2 — Turn Alert",
            "===========================",
            f"Instance:     {instance_key} ({inst_label})",
            f"Turn:         {turn} (Day {meta.get('day_float', '?')} of {MAX_DAY})",
            f"Status:       {meta.get('status', '?')} (exit_code={meta.get('exit_code')}, duration={meta.get('duration_seconds')}s)",
            f"Alert Reason: {', '.join(reasons)}",
            f"Called schedule-next: {meta.get('called_schedule_next')}",
            f"Rate limited: {meta.get('rate_limited')}",
            f"Error:        {meta.get('error') or '(none)'}",
            "",
            "Next Scheduled Wakeup:",
            f"  PT:     {next_sched.get('next_wakeup_pt')}",
            f"  UTC:    {next_sched.get('next_wakeup_utc')}",
            f"  Source: {next_sched.get('source')}",
            f"  Reason: {next_sched.get('reason')}",
            "",
            f"Raw CLI Usage: in={usage.get('input_tokens', 0):,} cached={usage.get('cached_tokens', 0):,} "
            f"out={usage.get('output_tokens', 0):,} (~${usage.get('api_equiv_usd', 0):.2f} API-equiv)",
            "",
            "--- Agent Final Message ---",
            final_msg[:4000],
            "",
            "--- Stderr Tail ---",
            stderr_tail,
        ]
    )

    html_body = (
        f"<html><body style='font-family:system-ui,-apple-system,sans-serif;line-height:1.45;color:#111'>"
        f"<h2 style='color:#b91c1c;margin-bottom:6px'>LM Virality v2 Alert — {html_mod.escape(inst_label)} Turn {turn}</h2>"
        f"<p><strong>Triggers:</strong> {html_mod.escape(', '.join(reasons))}<br>"
        f"<strong>Status:</strong> {html_mod.escape(str(meta.get('status', '?')))} "
        f"(exit_code={html_mod.escape(str(meta.get('exit_code')))}, duration={html_mod.escape(str(meta.get('duration_seconds')))}s)<br>"
        f"<strong>Called <code>schedule-next</code>:</strong> {meta.get('called_schedule_next')} | "
        f"<strong>Rate limited:</strong> {meta.get('rate_limited')}</p>"
        f"<p><strong>Next Wakeup:</strong> {html_mod.escape(str(next_sched.get('next_wakeup_pt')))} "
        f"<code>[{html_mod.escape(str(next_sched.get('source')))}]</code> — {html_mod.escape(str(next_sched.get('reason')))}</p>"
        f"<h3>Agent Final Message</h3>"
        f"<pre style='background:#f6f8fa;padding:12px;border-radius:6px;white-space:pre-wrap'>{html_mod.escape(final_msg[:4000])}</pre>"
        f"<h3>Stderr Tail</h3>"
        f"<pre style='background:#fef2f2;padding:12px;border-radius:6px;white-space:pre-wrap'>{html_mod.escape(stderr_tail)}</pre>"
        f"</body></html>"
    )
    return subject, text_body, html_body


def format_daily_health_digest(
    now_utc: datetime,
    snapshot: Dict[str, Any],
    runs_by_inst: Dict[str, List[Dict[str, Any]]],
    sched_by_inst: Dict[str, Dict[str, Any]],
    gpu_stats_by_inst: Dict[str, Tuple[float, float]],
    live_sub_health: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Tuple[str, str, str]:
    now_pt = now_utc.astimezone(PT_TZ)
    day_f = challenge_day_float(now_pt)
    cutoff_24h = now_utc - timedelta(hours=24)
    cutoff_7d = now_utc - timedelta(days=7)
    live_sub = live_sub_health or {}

    ch_stats = snapshot.get("channels") or {}
    scores = snapshot.get("scores") or {}
    c_score = (scores.get("claude") or {}).get("max_channel_subscribers", 0)
    g_score = (scores.get("gpt") or {}).get("max_channel_subscribers", 0)
    subject = f"[LM Virality v2 Daily] Day {day_f:.1f}/{MAX_DAY} — Claude {c_score} vs GPT {g_score} subs (Max Best Ch)"

    total_cpu_24h_s = total_cpu_cum_s = total_gpu_today_s = total_gpu_cum_s = 0.0
    inst_summaries: Dict[str, Dict[str, Any]] = {}

    for inst_key, inst in INSTANCES.items():
        rs = sorted(
            runs_by_inst.get(inst_key, []),
            key=lambda r: (int(r.get("turn", -1)), str(r.get("started_at", ""))),
        )
        deltas = compute_incremental_turn_usage(inst_key, rs)

        cpu_24h = cpu_cum = 0.0
        tok_24h = {"in": 0, "cached": 0, "out": 0, "usd": 0.0, "rl": 0}
        tok_7d = {"in": 0, "cached": 0, "out": 0, "usd": 0.0, "rl": 0}
        tok_all = {"in": 0, "cached": 0, "out": 0, "usd": 0.0}

        for r, d in zip(rs, deltas):
            dur = float(r.get("duration_seconds") or 0.0)
            cpu_cum += dur
            ts_raw = r.get("finished_at") or r.get("started_at")
            r_dt = None
            if ts_raw:
                try:
                    r_dt = datetime.fromisoformat(ts_raw).astimezone(timezone.utc)
                except ValueError:
                    pass
            is_rl = 1 if r.get("rate_limited") else 0

            tok_all["in"] += d["in"]
            tok_all["cached"] += d["cached"]
            tok_all["out"] += d["out"]
            tok_all["usd"] += d["usd"]

            if r_dt and r_dt >= cutoff_24h:
                cpu_24h += dur
                for k in ("in", "cached", "out", "usd"):
                    tok_24h[k] += d[k]
                tok_24h["rl"] += is_rl
            if r_dt and r_dt >= cutoff_7d:
                for k in ("in", "cached", "out", "usd"):
                    tok_7d[k] += d[k]
                tok_7d["rl"] += is_rl

        gpu_today_s, gpu_cum_s = gpu_stats_by_inst.get(inst_key, (0.0, 0.0))
        total_cpu_24h_s += cpu_24h
        total_cpu_cum_s += cpu_cum
        total_gpu_today_s += gpu_today_s
        total_gpu_cum_s += gpu_cum_s

        latest_final_msg = "(no completed turn message yet)"
        for r in reversed(rs):
            fm = (r.get("final_message") or "").strip()
            if fm:
                latest_final_msg = f"[Turn {r.get('turn', '?')} — {r.get('status', '?')}]\n{fm}"
                break

        inst_summaries[inst_key] = {
            "total_turns": len(rs),
            "n_ok": sum(1 for r in rs if r.get("status") == "completed"),
            "n_fail": sum(1 for r in rs if r.get("status") == "failed"),
            "n_missed_sched": sum(1 for r in rs if r.get("called_schedule_next") is False),
            "n_rl_all": sum(1 for r in rs if r.get("rate_limited") is True),
            "latest_final_msg": latest_final_msg,
            "tok_24h": tok_24h,
            "tok_7d": tok_7d,
            "tok_all": tok_all,
            "live_sub": live_sub.get(inst_key) or {"available": False},
            "sched": sched_by_inst.get(inst_key),
        }

    cpu_24h_usd = (total_cpu_24h_s / 3600.0) * MODAL_CPU_HOURLY_USD
    cpu_cum_usd = (total_cpu_cum_s / 3600.0) * MODAL_CPU_HOURLY_USD
    gpu_today_usd = (total_gpu_today_s / 3600.0) * MODAL_L4_HOURLY_USD
    gpu_cum_usd = (total_gpu_cum_s / 3600.0) * MODAL_L4_HOURLY_USD
    modal_24h_usd = cpu_24h_usd + gpu_today_usd
    modal_cum_usd = cpu_cum_usd + gpu_cum_usd
    modal_pct_free = round((modal_cum_usd / MODAL_MONTHLY_FREE_USD) * 100.0, 1)

    lines: List[str] = [
        "LM Virality Challenge v2 — Daily Health Digest",
        f"Timestamp: {now_pt.strftime('%Y-%m-%d %H:%M %Z')} | Day {day_f:.1f} of {MAX_DAY}",
        "=" * 78,
        "",
        "1. LIVE 6-CHANNEL SCOREBOARD (Official Score = Max Best Channel Subscribers)",
        "-" * 78,
    ]
    for inst_key, inst in INSTANCES.items():
        sc = scores.get(inst_key) or {}
        lines.append(
            f"[{inst_key.upper()}] {inst.display_name}  |  "
            f"SCORE: {sc.get('max_channel_subscribers', 0)} subs (best: {sc.get('best_channel', '-')})  "
            f"| Portfolio Total: {sc.get('total_subscribers', 0)} subs"
        )
        for ck, slug, dname in inst.channel_specs:
            st = ch_stats.get(ck) or {}
            vids = len(st["videos"]) if "videos" in st else st.get("video_count_api", 0)
            lines.append(
                f"  - {slug:<12} ({dname:<11} {st.get('handle') or '':<15})  "
                f"subs={st.get('subscribers', 0):>5}  views={st.get('sum_video_views', st.get('channel_views', 0)):>9,}  "
                f"vids={vids:>3}  likes={st.get('sum_video_likes', 0):>5}  cmts={st.get('sum_video_comments', 0):>4}"
            )
        lines.append("")

    lines += ["2. AGENT HEALTH, ERRORS & NEXT SCHEDULED WAKEUPS", "-" * 78]
    for inst_key, inst in INSTANCES.items():
        s = inst_summaries[inst_key]
        sched = s["sched"]
        nxt = (
            f"Turn {sched.get('next_turn')} @ {sched.get('next_wakeup_pt')} [{sched.get('source')}] — {sched.get('reason') or '(none)'}"
            if sched
            else "(no schedule written yet)"
        )
        lines.append(
            f"[{inst_key.upper()}] Turns={s['total_turns']} (ok={s['n_ok']}, fail={s['n_fail']}, "
            f"missed_schedule_next={s['n_missed_sched']}, rate_limits={s['n_rl_all']})"
        )
        lines.append(f"  Next Wakeup: {nxt}")
    lines.append("")

    lines += [
        "3. ESTIMATED MODAL SPEND",
        "-" * 78,
        f"  CPU Sandboxes (cpu=(1,8)/32GiB @ ${MODAL_CPU_HOURLY_USD:.2f}/hr): "
        f"24h={total_cpu_24h_s/60:.1f}m (${cpu_24h_usd:.2f}) | Cum={total_cpu_cum_s/3600:.2f}h (${cpu_cum_usd:.2f})",
        f"  L4 GPU Worker (@ ${MODAL_L4_HOURLY_USD:.2f}/hr):                  "
        f"Today={total_gpu_today_s/60:.1f}m (${gpu_today_usd:.2f}) | Cum={total_gpu_cum_s/3600:.2f}h (${gpu_cum_usd:.2f})",
        f"  TOTAL ESTIMATED MODAL SPEND: Today/24h=${modal_24h_usd:.2f} | "
        f"Cumulative=${modal_cum_usd:.2f} ({modal_pct_free:.1f}% of ${MODAL_MONTHLY_FREE_USD:.0f}/mo baseline)",
        "",
        "4. SUBSCRIPTION HEALTH (Official Live 5h/7d Quota + Deduplicated Incremental Tokens)",
        "-" * 78,
    ]
    for inst_key, inst in INSTANCES.items():
        s = inst_summaries[inst_key]
        t24, t7, tall, ls = s["tok_24h"], s["tok_7d"], s["tok_all"], s["live_sub"]
        plan = "Claude Pro" if inst_key == "claude" else "ChatGPT Plus / Codex"
        if ls.get("available"):
            q = (
                f"5h={ls.get('five_hour_pct', 0):.1f}% (resets {ls.get('five_hour_reset_pt')}) | "
                f"7d={ls.get('seven_day_pct', 0):.1f}% (resets {ls.get('seven_day_reset_pt')})"
            )
        else:
            q = f"unavailable ({ls.get('error', 'no telemetry yet')})"
        lines += [
            f"  [{inst_key.upper()}] {plan} — Live Quota: {q}",
            f"    24h incremental: in={t24['in']:,} (cached={t24['cached']:,}) out={t24['out']:,} | ~${t24['usd']:.2f} API-equiv | rate_limits={t24['rl']}",
            f"    7d incremental:  in={t7['in']:,} (cached={t7['cached']:,}) out={t7['out']:,} | ~${t7['usd']:.2f} API-equiv | rate_limits={t7['rl']}",
            f"    All-time cum.:   in={tall['in']:,} (cached={tall['cached']:,}) out={tall['out']:,} | ~${tall['usd']:.2f} API-equiv",
        ]
    lines += ["", "5. LATEST FINAL MESSAGES (Infra Complaints & End-of-Turn Notes)", "-" * 78]
    for inst_key, inst in INSTANCES.items():
        lines += [f"=== {inst.display_name} ({inst_key}) ===", inst_summaries[inst_key]["latest_final_msg"][:4000], ""]

    text_body = "\n".join(lines)

    html_parts = [
        "<html><body style='font-family:system-ui,-apple-system,sans-serif;line-height:1.45;color:#111;max-width:860px'>",
        f"<h2 style='margin-bottom:4px'>LM Virality v2 — Daily Health Digest (Day {day_f:.1f}/{MAX_DAY})</h2>",
        f"<p style='color:#555;margin-top:0'>{html_mod.escape(now_pt.strftime('%Y-%m-%d %H:%M %Z'))} | "
        f"<strong>Score:</strong> Claude <strong>{c_score}</strong> vs GPT <strong>{g_score}</strong> subs (Max Best Ch)</p>",
        "<h3>1. Live 6-Channel Scoreboard</h3>",
        "<table border='1' cellpadding='6' cellspacing='0' style='border-collapse:collapse;border-color:#ddd;font-size:13px;width:100%'>",
        "<tr style='background:#f3f4f6'><th>Model</th><th>Channel</th><th>Handle</th><th>Subs</th><th>Views</th><th>Videos</th><th>Likes</th><th>Comments</th></tr>",
    ]
    for inst_key, inst in INSTANCES.items():
        for ck, slug, dname in inst.channel_specs:
            st = ch_stats.get(ck) or {}
            vids = len(st["videos"]) if "videos" in st else st.get("video_count_api", 0)
            html_parts.append(
                f"<tr><td>{html_mod.escape(inst_key)}</td><td>{html_mod.escape(dname)} (<code>{html_mod.escape(slug)}</code>)</td>"
                f"<td>{html_mod.escape(st.get('handle') or '')}</td><td align='right'><strong>{st.get('subscribers', 0)}</strong></td>"
                f"<td align='right'>{st.get('sum_video_views', st.get('channel_views', 0)):,}</td>"
                f"<td align='right'>{vids}</td><td align='right'>{st.get('sum_video_likes', 0):,}</td>"
                f"<td align='right'>{st.get('sum_video_comments', 0):,}</td></tr>"
            )
    html_parts.append("</table><h3>2. Agent Health &amp; Next Wakeups</h3><ul>")
    for inst_key, inst in INSTANCES.items():
        s = inst_summaries[inst_key]
        sched = s["sched"]
        nxt_html = (
            f"Turn {sched.get('next_turn')} @ {html_mod.escape(str(sched.get('next_wakeup_pt')))} "
            f"<code>[{html_mod.escape(str(sched.get('source')))}]</code> — {html_mod.escape(str(sched.get('reason') or '(none)'))}"
            if sched
            else "(not scheduled yet)"
        )
        html_parts.append(
            f"<li><strong>{html_mod.escape(inst.display_name)}</strong>: "
            f"Turns={s['total_turns']} (ok={s['n_ok']}, fail={s['n_fail']}, missed_schedule_next={s['n_missed_sched']}, rate_limits={s['n_rl_all']})<br>"
            f"Next Wakeup: {nxt_html}</li>"
        )
    html_parts += [
        "</ul>",
        f"<h3>3. Estimated Modal Spend</h3><p>"
        f"CPU (cpu=(1,8)/32GiB @ ${MODAL_CPU_HOURLY_USD:.2f}/hr): 24h {total_cpu_24h_s/60:.1f}m (${cpu_24h_usd:.2f}) | Cum {total_cpu_cum_s/3600:.2f}h (${cpu_cum_usd:.2f})<br>"
        f"L4 GPU (@ ${MODAL_L4_HOURLY_USD:.2f}/hr): Today {total_gpu_today_s/60:.1f}m (${gpu_today_usd:.2f}) | Cum {total_gpu_cum_s/3600:.2f}h (${gpu_cum_usd:.2f})<br>"
        f"<strong>Total: Today/24h ${modal_24h_usd:.2f} | Cumulative ${modal_cum_usd:.2f}</strong></p>",
        "<h3>4. Subscription Health (Official Live 5h/7d Quota + Deduplicated Tokens)</h3><ul>",
    ]
    for inst_key, inst in INSTANCES.items():
        s = inst_summaries[inst_key]
        t24, t7, tall, ls = s["tok_24h"], s["tok_7d"], s["tok_all"], s["live_sub"]
        plan = "Claude Pro" if inst_key == "claude" else "ChatGPT Plus / Codex"
        if ls.get("available"):
            q_html = (
                f"<strong>5h: {ls.get('five_hour_pct', 0):.1f}%</strong> (resets {html_mod.escape(str(ls.get('five_hour_reset_pt')))}) · "
                f"<strong>7d: {ls.get('seven_day_pct', 0):.1f}%</strong> (resets {html_mod.escape(str(ls.get('seven_day_reset_pt')))})"
            )
        else:
            q_html = f"<em>live quota unavailable ({html_mod.escape(str(ls.get('error', 'no telemetry')))})</em>"
        html_parts.append(
            f"<li><strong>{html_mod.escape(inst.display_name)}</strong> ({plan}) — {q_html}<br>"
            f"24h incremental: ~${t24['usd']:.2f} API-equiv (in={t24['in']:,}, cached={t24['cached']:,}, out={t24['out']:,}, rate_limits={t24['rl']})<br>"
            f"7d incremental: ~${t7['usd']:.2f} API-equiv (in={t7['in']:,}, cached={t7['cached']:,}, out={t7['out']:,}, rate_limits={t7['rl']})<br>"
            f"All-time cumulative: ~${tall['usd']:.2f} API-equiv (in={tall['in']:,}, cached={tall['cached']:,}, out={tall['out']:,})</li>"
        )
    html_parts.append("</ul><h3>5. Latest Final Messages (Infra Feedback)</h3>")
    for inst_key, inst in INSTANCES.items():
        html_parts.append(
            f"<h4>{html_mod.escape(inst.display_name)} ({html_mod.escape(inst_key)})</h4>"
            f"<pre style='background:#f6f8fa;padding:12px;border-radius:6px;white-space:pre-wrap;font-size:12px'>"
            f"{html_mod.escape(inst_summaries[inst_key]['latest_final_msg'][:4000])}</pre>"
        )
    html_parts.append("</body></html>")
    return subject, text_body, "\n".join(html_parts)


def run_daily_health_digest() -> Dict[str, Any]:
    now_utc = datetime.now(timezone.utc)
    try:
        snapshot = snapshot_all_channels_metrics()
    except Exception:
        state_vol.reload()
        latest = Path("/state/metrics/latest_snapshot.json")
        snapshot = json.loads(latest.read_text(encoding="utf-8")) if latest.exists() else {}

    state_vol.reload()
    runs_by_inst: Dict[str, List[Dict[str, Any]]] = {k: [] for k in INSTANCES}
    runs_dir = Path("/state/runs")
    if runs_dir.exists():
        for rf in sorted(runs_dir.glob("*.json")):
            try:
                r = json.loads(rf.read_text(encoding="utf-8"))
                if r.get("instance") in runs_by_inst:
                    runs_by_inst[r["instance"]].append(r)
            except Exception:
                pass

    sched_by_inst: Dict[str, Dict[str, Any]] = {}
    for ik in INSTANCES:
        sf = Path(f"/state/schedules/{ik}.json")
        if sf.exists():
            try:
                sched_by_inst[ik] = json.loads(sf.read_text(encoding="utf-8"))
            except Exception:
                pass

    gpu_stats = {ik: sum_gpu_usage_seconds(ik, now_utc) for ik in INSTANCES}
    live_sub = fetch_live_subscription_health(now_utc)
    subject, text_body, html_body = format_daily_health_digest(
        now_utc, snapshot, runs_by_inst, sched_by_inst, gpu_stats, live_sub
    )
    return {
        "subject": subject,
        "email": send_email(subject, text_body, html_body),
        "live_sub_health": live_sub,
        "text_preview": text_body[:2500],
    }
