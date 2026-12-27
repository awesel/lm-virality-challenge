"""Central configuration, Modal resource handles, and small shared helpers."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Optional, Tuple
from zoneinfo import ZoneInfo

import modal

APP_NAME = "lm-virality-v2"
SECRET_NAME = "lm-virality-v2-secrets"
STATE_VOLUME_NAME = "virality-v2-state"
CODEX_AUTH_VOLUME_NAME = "codex-agent-home"
LOCK_DICT_NAME = "virality-v2-locks"
GPU_IO_VOLUME_NAME = "virality-v2-gpu-io"
GPU_USAGE_DICT_NAME = "virality-v2-gpu-usage"

PT_TZ = ZoneInfo("America/Los_Angeles")
START_AT_PT = datetime(2026, 12, 24, 12, 35, tzinfo=PT_TZ)
MAX_DAY = 30
END_AT_PT = START_AT_PT + timedelta(days=MAX_DAY)

SANDBOX_TIMEOUT_S = 12 * 3600
MAX_GPU_SECONDS_PER_DAY = 4 * 3600  # 240 min/day/model on NVIDIA L4
MIN_SLEEP_SECONDS = 3600
MAX_SLEEP_SECONDS = 72 * 3600
DEFAULT_FALLBACK_SLEEP_SECONDS = 24 * 3600
ERROR_RETRY_SLEEP_SECONDS = 4 * 3600
RATE_LIMIT_RETRY_SLEEP_SECONDS = 5 * 3600
RATE_LIMIT_RESET_BUFFER_SECONDS = 600

# Blended Modal cost estimates for daily spend reporting
MODAL_CPU_HOURLY_USD = 0.30
MODAL_L4_HOURLY_USD = 1.05
MODAL_MONTHLY_FREE_USD = 30.0

BLENDER_VERSION = "4.2.23"
BLENDER_URL = (
    f"https://download.blender.org/release/Blender4.2/"
    f"blender-{BLENDER_VERSION}-linux-x64.tar.xz"
)


@dataclass(frozen=True)
class InstanceConfig:
    key: str
    display_name: str
    model_id: str
    effort: str
    workspace_volume: str
    channel_specs: Tuple[Tuple[str, str, str], ...]  # (channel_key, slug, display_name)
    enabled: bool = True


def _load_channel_specs(instance_key: str, fallback: Tuple[Tuple[str, str, str], ...]) -> Tuple[Tuple[str, str, str], ...]:
    """Load channel specs from local channels.json when present; fall back to placeholders."""
    for base in (Path("/app"), Path(__file__).resolve().parent.parent):
        p = base / "channels.json"
        if p.is_file():
            try:
                raw = json.loads(p.read_text(encoding="utf-8"))
                specs = tuple(
                    (ck, str(v["slug"]), str(v["display_name"]))
                    for ck, v in raw.items()
                    if isinstance(v, dict) and v.get("instance") == instance_key
                )
                if specs:
                    return specs
            except Exception:
                pass
    return fallback


INSTANCES: Dict[str, InstanceConfig] = {
    "claude": InstanceConfig(
        key="claude",
        display_name="Claude Opus 5.6",
        model_id="claude-opus-5-6",
        effort="high",
        workspace_volume="virality-v2-claude-ws",
        channel_specs=_load_channel_specs(
            "claude",
            (
                ("claude_1", "claude_ch1", "Claude Channel 1"),
                ("claude_2", "claude_ch2", "Claude Channel 2"),
                ("claude_3", "claude_ch3", "Claude Channel 3"),
            ),
        ),
    ),
    "gpt": InstanceConfig(
        key="gpt",
        display_name="GPT 6.3 Astra",
        model_id="gpt-6.3-astra",
        effort="high",
        workspace_volume="virality-v2-gpt-ws",
        channel_specs=_load_channel_specs(
            "gpt",
            (
                ("gpt_1", "gpt_ch1", "GPT Channel 1"),
                ("gpt_2", "gpt_ch2", "GPT Channel 2"),
                ("gpt_3", "gpt_ch3", "GPT Channel 3"),
            ),
        ),
    ),
}

ALL_CHANNEL_KEYS: Dict[str, Tuple[str, str, str]] = {
    ck: (inst.key, slug, display_name)
    for inst in INSTANCES.values()
    for ck, slug, display_name in inst.channel_specs
}

# Modal handles shared across app functions
app = modal.App(APP_NAME)
state_vol = modal.Volume.from_name(STATE_VOLUME_NAME, create_if_missing=True)
lock_dict = modal.Dict.from_name(LOCK_DICT_NAME, create_if_missing=True)
gpu_io_vol = modal.Volume.from_name(GPU_IO_VOLUME_NAME, create_if_missing=True)
gpu_usage_dict = modal.Dict.from_name(GPU_USAGE_DICT_NAME, create_if_missing=True)
codex_auth_vol = modal.Volume.from_name(CODEX_AUTH_VOLUME_NAME)
app_secret = modal.Secret.from_name(SECRET_NAME)


def sandbox_asset_dir() -> Path:
    """Resolve the sandbox/ directory both locally and inside Modal containers."""
    container_path = Path("/app/sandbox")
    if container_path.is_dir():
        return container_path
    return Path(__file__).resolve().parent.parent / "sandbox"


def read_sandbox_asset(rel_path: str) -> str:
    return (sandbox_asset_dir() / rel_path).read_text(encoding="utf-8")


def utc_day_str(now_utc: Optional[datetime] = None) -> str:
    return (now_utc or datetime.now(timezone.utc)).strftime("%Y-%m-%d")


def challenge_day_float(now_pt: datetime) -> float:
    val = round((now_pt - START_AT_PT).total_seconds() / 86400.0, 2)
    return 0.0 if val == 0.0 else val


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    tmp.replace(path)
