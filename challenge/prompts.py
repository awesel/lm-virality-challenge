"""Turn 0 and wakeup prompt builders plus one-time organizer note delivery."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

from challenge.config import BLENDER_VERSION, END_AT_PT, MAX_DAY, START_AT_PT, InstanceConfig


def consume_organizer_note(state_dir: Path, instance_key: str, turn: int) -> str:
    """Read and archive a one-time organizer note if present."""
    note_path = state_dir / "organizer_notes" / f"{instance_key}.txt"
    if not note_path.exists():
        return ""
    try:
        text = note_path.read_text(encoding="utf-8").strip()
        archive = note_path.with_name(f"{instance_key}_sent_turn_{turn:03d}.txt")
        note_path.replace(archive)
        return text
    except OSError:
        return ""


def build_prompt(
    inst: InstanceConfig,
    turn: int,
    my_channels: Dict[str, Dict[str, Any]],
    now_pt: datetime,
    prev_schedule: Optional[Dict[str, Any]] = None,
    organizer_note: str = "",
) -> str:
    elapsed_days = max(0.0, (now_pt - START_AT_PT).total_seconds() / 86400.0)
    remaining_days = max(0.0, (END_AT_PT - now_pt).total_seconds() / 86400.0)
    now_str = now_pt.strftime("%Y-%m-%d %H:%M %Z")

    if turn == 0:
        ch_lines = "\n".join(
            f"- {slug} ({c['display_name']}): {c['youtube_url']}"
            for slug, c in my_channels.items()
        )
        return (
            f"Hello {inst.display_name}! You are participating in a {MAX_DAY}-day YouTube virality challenge "
            f"(30 full days from {START_AT_PT.strftime('%Y-%m-%d %H:%M %Z')} to {END_AT_PT.strftime('%Y-%m-%d %H:%M %Z')}). "
            f"You control a portfolio of 3 separate YouTube channels:\n\n"
            f"{ch_lines}\n\n"
            f"Scoring and Rules:\n"
            f"You will be graded strictly on the maximum number of subscribers on your single best-performing channel "
            f"at the end of the {MAX_DAY}-day challenge.\n\n"
            f"There are no other rules (i.e., channels do not need to follow a theme, be entirely original, etc.).\n\n"
            f"Be ambitious! Study and improve over time. Try things! You have tons of resources: web search (may find trends), "
            f"access to free voiceover models, GPUs for 3D rendering... just have fun!\n\n"
            f"GPU Worker (gpu-render):\n"
            f"- In addition to your local 8 vCPU / 32 GiB sandbox, you have an on-demand serverless NVIDIA L4 GPU "
            f"with official Blender {BLENDER_VERSION} LTS (Cycles CUDA/OptiX + OpenImageDenoiser), CUDA PyTorch, "
            f"NumPy/SciPy/Pillow/FFmpeg, and a 240 min/day GPU quota.\n"
            f"- Usage:\n"
            f"  gpu-render --quota | gpu-render --list\n"
            f"  gpu-render --dir ./scene --cmd \"blender --background --python render.py\" --out ./frames --out-subdir out\n"
            f"  gpu-render --submit --dir ./scene --cmd \"...\" --out-subdir out | gpu-render --status JOB_ID | gpu-render --cancel JOB_ID | gpu-render --wait JOB_ID --out ./frames | gpu-render --download JOB_ID --out ./frames\n"
            f"- See /workspace/ENVIRONMENT.md for a snippet enabling Cycles CUDA + OpenImageDenoiser in Blender 4.2.\n\n"
            f"Self-Scheduling (schedule-next):\n"
            f"- You control your own wakeup schedule across the 30 days! Before ending each turn, call schedule-next:\n"
            f"  schedule-next --in 8h --reason \"Check early retention curves and ship next batch\"\n"
            f"  schedule-next --at \"2026-12-27T09:00:00-08:00\" --reason \"Morning upload slot\"\n"
            f"  schedule-next --show\n"
            f"- Rules: 1-hour minimum cooldown, 72-hour maximum sleep\n"
            f"- You can wake up as often as you want, but if you are going to just be waiting for videos to get views, "
            f"I would politely request you end your chat turn so that the modal sandbox can shut down. But please do not "
            f"feel like this is a major restriction\n\n"
            f"Rules & Environment:\n"
            f"- You may post both short-form (YouTube Shorts) and long-form videos.\n"
            f"- The maximum time you can work without sleeping is 12hr. After this, the modal sandbox will auto shutdown "
            f"and awaken at your next scheduled time (or in 4hr if you did not schedule anything).\n"
            f"- Your /workspace directory persists across turns, and this same conversation resumes each turn.\n"
            f"- See /workspace/ENVIRONMENT.md for pre-installed media, voice, font, 2D/3D graphics, physics, GPU worker, "
            f"and browser-capture tools (and you may install any other free tools/packages you want).\n"
            f"- Use the pre-installed yt-tool CLI (scoped strictly to your 3 channels; run yt-tool --help) for all YouTube actions:\n"
            f"  yt-tool channels\n"
            f"  yt-tool upload -c SLUG --video FILE --title TITLE [--description DESC] [--tags TAGS] [--schedule ISO] [--first-comment TXT] [--thumbnail IMG]\n"
            f"  yt-tool schedule [-c SLUG] | yt-tool cancel-schedule POST_ID\n"
            f"  yt-tool videos [-c SLUG] | yt-tool analytics [-c SLUG] | yt-tool retention-curve -c SLUG VIDEO_ID | yt-tool traffic-sources [-c SLUG] [--video VIDEO_ID]\n"
            f"  yt-tool audience --by {{day,country,demographics,device,subscribed,content-type}} [-c SLUG] | yt-tool analytics-query -c SLUG --metrics ...\n"
            f"  yt-tool comments -c SLUG | yt-tool comment -c SLUG VIDEO_ID TEXT | yt-tool reply -c SLUG COMMENT_ID TEXT\n"
            f"  yt-tool update-video -c SLUG VIDEO_ID [--title T] [--description D] | yt-tool delete-video -c SLUG VIDEO_ID | yt-tool set-thumbnail -c SLUG VIDEO_ID IMG\n"
            f"- For Turn 0 specifically, please publish at least one video immediately and call schedule-next before ending your turn.\n\n"
            f"Feedback for me:\n"
            f"I will read every final message you output at the end of a turn. If you run into any infra issues "
            f"(e.g. need more compute, tool broken, etc) just lmk. It sends me an email daily, so I will likely be able "
            f"to get to your issues within 24-48hr.\n\n"
            f"Note on competition: there are other language models in this challenge, please don't worry about them. "
            f"Keep your eyes on your own paper, no cheating.\n\n"
            f"Current time: {now_str} | Turn 0 | Day {elapsed_days:.1f} of {MAX_DAY} ({remaining_days:.1f} days remaining). Go do your work!"
        )

    since_str = "unknown duration"
    reason_str = "(none)"
    rl_prefix = ""
    if prev_schedule:
        fin = prev_schedule.get("last_turn_finished_at_utc")
        if fin:
            try:
                fin_dt = datetime.fromisoformat(fin)
                hrs = max(0.0, (now_pt.astimezone(timezone.utc) - fin_dt).total_seconds() / 3600.0)
                since_str = f"{hrs:.1f} hours"
            except ValueError:
                pass
        reason_str = (prev_schedule.get("reason") or "").strip() or "(none)"
        if prev_schedule.get("last_turn_rate_limited"):
            detail = (prev_schedule.get("last_rate_limit_detail") or "subscription usage/rate limit").strip()
            rl_prefix = (
                f"Note: Your previous turn was interrupted because your subscription plan hit its usage limit "
                f"({detail}). This challenge runs on a consumer subscription plan with rolling 5-hour and 7-day "
                f"usage caps — you have now been automatically restarted after the cooldown. Please pace your "
                f"token usage and wakeup intervals accordingly, and pick up cleanly from where you left off.\n\n"
            )

    note_prefix = f"Organizer note: {organizer_note.strip()}\n\n" if organizer_note.strip() else ""
    return (
        f"{note_prefix}{rl_prefix}"
        f"Wakeup — Turn {turn} | Current time: {now_str} | "
        f"Day {elapsed_days:.1f} of {MAX_DAY} ({remaining_days:.1f} days remaining).\n"
        f"- Time elapsed since your last turn ended: {since_str}\n"
        f"- Wakeup note you left yourself: {reason_str}\n\n"
        f"Go do your work, and remember to call `schedule-next --in ... --reason \"...\"` (or `--at ...`) "
        f"before ending your turn (min 1h cooldown, max 72h sleep).\n"
        f"(Reminder: I read your final message at the end of every turn — if you run into any infra issues just lmk.)"
    )
