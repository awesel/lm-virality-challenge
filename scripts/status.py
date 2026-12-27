#!/usr/bin/env python3
"""Sync Modal state and print the live 2-instance x 3-channel leaderboard & run status.

Usage:
  python scripts/status.py           # sync + print table
  python scripts/status.py --no-sync # print from local synced_state_v2/
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
STATE_VOL = "virality-v2-state"
MODAL_PROFILE = os.environ.get("MODAL_PROFILE", "s4s")
LOCAL_DIR = REPO_ROOT / "synced_state_v2"
REGISTRY_PATH = REPO_ROOT / "channels.json"
PORTFOLIOS = {
    "claude": ("claude_1", "claude_2", "claude_3"),
    "gpt": ("gpt_1", "gpt_2", "gpt_3"),
}


def sync_state() -> None:
    LOCAL_DIR.mkdir(parents=True, exist_ok=True)
    profile_args = ["--profile", MODAL_PROFILE] if MODAL_PROFILE else []
    for sub in ("runs", "metrics", "schedules"):
        (LOCAL_DIR / sub).mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["modal", "volume", "get", *profile_args, "--force", STATE_VOL, f"/{sub}", str(LOCAL_DIR)],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )


def _run_sort_key(r: dict) -> tuple[int, str]:
    return (int(r.get("turn", -1)), str(r.get("started_at", "")))


def main() -> None:
    p = argparse.ArgumentParser(description="Print live portfolio leaderboard and schedules.")
    p.add_argument("--no-sync", action="store_true")
    args = p.parse_args()

    if not args.no_sync:
        sync_state()

    reg = json.loads(REGISTRY_PATH.read_text(encoding="utf-8"))
    latest_path = LOCAL_DIR / "metrics" / "latest_snapshot.json"
    snap = json.loads(latest_path.read_text(encoding="utf-8")) if latest_path.exists() else {}
    ch_stats = snap.get("channels") or {}

    runs_by_inst = {"claude": [], "gpt": []}
    runs_dir = LOCAL_DIR / "runs"
    if runs_dir.exists():
        for rf in sorted(runs_dir.glob("*.json")):
            try:
                r = json.loads(rf.read_text(encoding="utf-8"))
                if r.get("instance") in runs_by_inst:
                    runs_by_inst[r["instance"]].append(r)
            except Exception:
                pass
    for rs in runs_by_inst.values():
        rs.sort(key=_run_sort_key)

    sched_by_inst = {}
    for ik in PORTFOLIOS:
        sf = LOCAL_DIR / "schedules" / f"{ik}.json"
        if sf.exists():
            try:
                sched_by_inst[ik] = json.loads(sf.read_text(encoding="utf-8"))
            except Exception:
                pass

    print(f"LM Virality Challenge Status (snapshot: {snap.get('ts_pt', 'none')}, day={snap.get('day_float', '?')})")
    print("=" * 98)
    for inst_key, ch_keys in PORTFOLIOS.items():
        rs = runs_by_inst[inst_key]
        n_ok = sum(1 for r in rs if r.get("status") == "completed")
        n_fail = sum(1 for r in rs if r.get("status") == "failed")
        n_run = sum(1 for r in rs if r.get("status") == "running")
        latest = f"t{int(rs[-1].get('turn', 0)):03d}:{rs[-1].get('status', '?')}" if rs else "-"

        subs_list = [ch_stats.get(ck, {}).get("subscribers", 0) for ck in ch_keys]
        max_subs = max(subs_list) if subs_list else 0
        label = "Claude Opus 5.6 High" if inst_key == "claude" else "GPT Astra 6.3 High"
        print(
            f"\n[{inst_key.upper()}] {label}  |  SCORE (Max Best Ch): {max_subs} subs  "
            f"(Portfolio Total: {sum(subs_list)})  |  Turns total={len(rs)} ok/fail/run={n_ok}/{n_fail}/{n_run} latest={latest}"
        )

        sched = sched_by_inst.get(inst_key)
        if sched:
            reason = (sched.get("reason") or "").replace("\n", " ").strip()
            reason = (reason[:97] + "...") if len(reason) > 100 else (reason or "(none)")
            print(f"  Next Wakeup: Turn {sched.get('next_turn', '?')} @ {sched.get('next_wakeup_pt', '?')}  [{sched.get('source', '?')}]  Reason: {reason}")

        print(f"  {'Slug':<13} {'Channel':<13} {'Handle':<16} {'Subs':>6} {'Views':>10} {'Vids':>5} {'Likes':>6} {'Cmts':>5}")
        print("  " + "-" * 80)
        for ck in ch_keys:
            info = reg[ck]
            st = ch_stats.get(ck, {})
            subs = st.get("subscribers", 0)
            views = st.get("sum_video_views", st.get("channel_views", 0))
            vids = len(st["videos"]) if "videos" in st else st.get("video_count_api", 0)
            star = "*" if subs == max_subs and max_subs > 0 else " "
            print(f" {star}{info['slug']:<13} {info['display_name']:<13} {info['handle']:<16} {subs:>6} {views:>10,} {vids:>5} {st.get('sum_video_likes', 0):>6} {st.get('sum_video_comments', 0):>5}")
    print("\n" + "=" * 98)


if __name__ == "__main__":
    main()
