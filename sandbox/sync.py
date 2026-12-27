#!/usr/bin/env python3
"""Mirror /workspace/.home_persist <-> /tmp/agent_home with SQLite WAL safety."""

from __future__ import annotations

import argparse
import os
import shutil
import sqlite3
from pathlib import Path

WORKSPACE = Path("/workspace")
HOME_LINK = WORKSPACE / ".home"
HOME_PERSIST = WORKSPACE / ".home_persist"
LOCAL_HOME = Path("/tmp/agent_home")


def _clean_stale_wals(codex_dir: Path) -> None:
    if not codex_dir.is_dir():
        return
    for entry in list(codex_dir.iterdir()):
        if entry.name.endswith(("-wal", "-shm")):
            base = codex_dir / entry.name.rsplit("-", 1)[0]
            try:
                if not base.exists() or entry.stat().st_mtime < base.stat().st_mtime - 2:
                    entry.unlink(missing_ok=True)
            except OSError:
                pass


def _verify_sqlite_dbs(codex_dir: Path, *, checkpoint: bool = False) -> None:
    if not codex_dir.is_dir():
        return
    for entry in list(codex_dir.iterdir()):
        if not entry.name.endswith((".sqlite", ".db")):
            continue
        try:
            con = sqlite3.connect(entry, timeout=20)
            if checkpoint:
                con.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            chk = con.execute("PRAGMA quick_check;").fetchone()
            if not chk or chk[0] != "ok":
                con.execute("REINDEX;")
            if checkpoint:
                con.execute("PRAGMA journal_mode=DELETE;")
            con.commit()
            con.close()
        except Exception:
            pass


def sync_in() -> None:
    """Hydrate local SSD /tmp/agent_home from /workspace/.home_persist and symlink /workspace/.home."""
    WORKSPACE.mkdir(parents=True, exist_ok=True)

    # One-time O(1) migration from a legacy real /workspace/.home directory.
    if HOME_LINK.is_dir() and not HOME_LINK.is_symlink():
        if not HOME_PERSIST.exists():
            HOME_LINK.rename(HOME_PERSIST)
        else:
            shutil.copytree(HOME_LINK, HOME_PERSIST, dirs_exist_ok=True, symlinks=True)
            shutil.rmtree(HOME_LINK, ignore_errors=True)

    HOME_PERSIST.mkdir(parents=True, exist_ok=True)
    shutil.rmtree(LOCAL_HOME, ignore_errors=True)
    shutil.copytree(HOME_PERSIST, LOCAL_HOME, dirs_exist_ok=True, symlinks=True)
    (LOCAL_HOME / ".claude").mkdir(parents=True, exist_ok=True)
    (LOCAL_HOME / ".codex").mkdir(parents=True, exist_ok=True)

    if HOME_LINK.is_symlink() or HOME_LINK.exists():
        try:
            HOME_LINK.unlink()
        except IsADirectoryError:
            shutil.rmtree(HOME_LINK, ignore_errors=True)
    os.symlink(LOCAL_HOME, HOME_LINK)

    codex_dir = LOCAL_HOME / ".codex"
    _clean_stale_wals(codex_dir)
    _verify_sqlite_dbs(codex_dir, checkpoint=False)


def sync_back() -> None:
    """Checkpoint SQLite WALs and persist /tmp/agent_home back to /workspace/.home_persist."""
    HOME_PERSIST.mkdir(parents=True, exist_ok=True)
    local_codex = LOCAL_HOME / ".codex"
    persist_codex = HOME_PERSIST / ".codex"

    _verify_sqlite_dbs(local_codex, checkpoint=True)
    for directory in (local_codex, persist_codex):
        if directory.is_dir():
            for entry in list(directory.iterdir()):
                if entry.name.endswith(("-wal", "-shm", "-journal")):
                    try:
                        entry.unlink(missing_ok=True)
                    except OSError:
                        pass

    if LOCAL_HOME.is_dir():
        shutil.copytree(LOCAL_HOME, HOME_PERSIST, dirs_exist_ok=True, symlinks=True)

    for transient in (".current_prompt.txt", ".run_agent.sh"):
        try:
            (WORKSPACE / transient).unlink(missing_ok=True)
        except OSError:
            pass


def main() -> None:
    parser = argparse.ArgumentParser(description="Sync agent HOME between Modal Volume and local SSD.")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--in", dest="mode_in", action="store_true", help="Hydrate /tmp/agent_home from volume")
    group.add_argument("--back", dest="mode_back", action="store_true", help="Persist /tmp/agent_home back to volume")
    args = parser.parse_args()
    if args.mode_in:
        sync_in()
    else:
        sync_back()


if __name__ == "__main__":
    main()
