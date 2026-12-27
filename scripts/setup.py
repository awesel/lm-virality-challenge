#!/usr/bin/env python3
"""Interactive Google OAuth + Zernio linking + Modal Secret provisioning.

Usage:
  python scripts/setup.py --auth claude_1 gpt_1 claude_2 gpt_2 claude_3 gpt_3
  python scripts/setup.py --sync-zernio
  python scripts/setup.py --push-modal-secret [--profile NAME]
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import subprocess
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, Dict, Optional

REPO_ROOT = Path(__file__).resolve().parent.parent
CLIENT_SECRET_PATH = REPO_ROOT / "client_secret.json"
ENV_PATH = REPO_ROOT / ".env"
REGISTRY_PATH = REPO_ROOT / "channels.json"
TOKENS_PATH = REPO_ROOT / "v2" / "v2_tokens.json" if (REPO_ROOT / "v2" / "v2_tokens.json").exists() else REPO_ROOT / "tokens.json"
MODAL_SECRET_NAME = "lm-virality-v2-secrets"
ZERNIO_BASE = "https://zernio.com/api/v1"

SCOPES = [
    "https://www.googleapis.com/auth/youtube.force-ssl",
    "https://www.googleapis.com/auth/yt-analytics.readonly",
]
ALL_CHANNELS = ("claude_1", "gpt_1", "claude_2", "gpt_2", "claude_3", "gpt_3")


def http_json(url: str, headers: Optional[Dict[str, str]] = None, data: Optional[bytes] = None) -> Dict[str, Any]:
    req = urllib.request.Request(url, data=data, headers=headers or {})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode("utf-8"))


def load_env() -> Dict[str, str]:
    env_map: Dict[str, str] = {}
    if ENV_PATH.exists():
        for line in ENV_PATH.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.strip().startswith("#"):
                k, v = line.split("=", 1)
                env_map[k.strip()] = v.strip().strip('"').strip("'")
    return env_map


def load_client() -> Dict[str, Any]:
    raw = json.loads(CLIENT_SECRET_PATH.read_text(encoding="utf-8"))
    return raw.get("installed") or raw.get("web") or raw


def load_tokens() -> Dict[str, Any]:
    return json.loads(TOKENS_PATH.read_text(encoding="utf-8")) if TOKENS_PATH.exists() else {}


def save_tokens(data: Dict[str, Any]) -> None:
    TOKENS_PATH.parent.mkdir(parents=True, exist_ok=True)
    TOKENS_PATH.write_text(json.dumps(data, indent=2), encoding="utf-8")


def authorize_channel(cfg: Dict[str, Any], registry: Dict[str, Any], requested_key: str) -> tuple[str, Dict[str, Any]]:
    result: Dict[str, Optional[str]] = {"code": None, "error": None}
    id_to_key = {v["channel_id"]: k for k, v in registry.items()}
    hint = registry.get(requested_key, {})

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            pass

        def do_GET(self) -> None:
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            if "code" in qs:
                result["code"] = qs["code"][0]
                body = b"<html><body><h3>Authorized! You can close this tab.</h3></body></html>"
            else:
                result["error"] = qs.get("error", ["unknown"])[0]
                body = f"<html><body><h3>Error: {result['error']}</h3></body></html>".encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = HTTPServer(("127.0.0.1", 0), Handler)
    redirect_uri = f"http://127.0.0.1:{server.server_address[1]}"
    url = cfg["auth_uri"] + "?" + urllib.parse.urlencode(
        {
            "client_id": cfg["client_id"],
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": " ".join(SCOPES),
            "access_type": "offline",
            "prompt": "select_account consent",
        }
    )
    print(f"\n>>> Authorizing {requested_key}: {hint.get('display_name', requested_key)} ({hint.get('handle', '')})", flush=True)
    webbrowser.open(url)
    while result["code"] is None and result["error"] is None:
        server.handle_request()
    server.server_close()

    if result["error"]:
        raise SystemExit(f"OAuth failed for {requested_key}: {result['error']}")

    tok = http_json(
        cfg["token_uri"],
        data=urllib.parse.urlencode(
            {
                "code": result["code"],
                "client_id": cfg["client_id"],
                "client_secret": cfg["client_secret"],
                "redirect_uri": redirect_uri,
                "grant_type": "authorization_code",
            }
        ).encode("utf-8"),
    )
    ch_resp = http_json(
        "https://www.googleapis.com/youtube/v3/channels?part=id,snippet&mine=true",
        headers={"Authorization": f"Bearer {tok['access_token']}"},
    )
    item = (ch_resp.get("items") or [{}])[0]
    sn = item.get("snippet") or {}
    handle, ch_id = sn.get("customUrl") or "", item.get("id") or ""
    mapped_key = id_to_key.get(ch_id, requested_key)
    yt_url = f"https://www.youtube.com/{handle}" if handle.startswith("@") else f"https://www.youtube.com/channel/{ch_id}"

    entry = {
        "channel_key": mapped_key,
        "channel_id": ch_id,
        "channel_title": sn.get("title", ""),
        "channel_handle": handle,
        "youtube_url": yt_url,
        "refresh_token": tok.get("refresh_token", ""),
    }
    print(f"    Saved {mapped_key} -> {entry['channel_title']} ({yt_url})", flush=True)
    return mapped_key, entry


def sync_zernio_accounts(tokens: Dict[str, Any], registry: Dict[str, Any]) -> None:
    zkey = load_env().get("ZERNIO_API_KEY", "")
    if not zkey:
        raise SystemExit("ZERNIO_API_KEY not found in .env")
    res = http_json(f"{ZERNIO_BASE}/accounts", headers={"Authorization": f"Bearer {zkey}"})
    accounts = res.get("accounts") or res.get("data") or (res if isinstance(res, list) else [])
    for acc in accounts:
        if acc.get("platform") != "youtube":
            continue
        aid = acc.get("_id") or acc.get("id") or ""
        uname = (acc.get("username") or "").lower().lstrip("@")
        dname = (acc.get("displayName") or "").lower()
        pid = acc.get("platformUserId") or ""
        for ch_key, info in registry.items():
            if pid == info["channel_id"] or uname == info["handle"].lower().lstrip("@") or dname == info["display_name"].lower():
                tokens.setdefault(ch_key, {"channel_key": ch_key, "channel_id": info["channel_id"], "youtube_url": info["url"]})
                tokens[ch_key]["zernio_account_id"] = aid
                print(f"Matched Zernio account {aid} -> {ch_key} ({info['display_name']})")


def ensure_gpu_worker_token(env_map: Dict[str, str]) -> str:
    tok = env_map.get("GPU_WORKER_TOKEN", "").strip()
    if tok:
        return tok
    tok = secrets.token_hex(32)
    existing = ENV_PATH.read_text(encoding="utf-8") if ENV_PATH.exists() else ""
    prefix = "" if (not existing or existing.endswith("\n")) else "\n"
    with ENV_PATH.open("a", encoding="utf-8") as f:
        f.write(f"{prefix}GPU_WORKER_TOKEN={tok}\n")
    env_map["GPU_WORKER_TOKEN"] = tok
    return tok


def push_modal_secret(profile: str = "") -> None:
    cfg, tokens, env_map = load_client(), load_tokens(), load_env()
    missing_oauth = [k for k in ALL_CHANNELS if k not in tokens or not tokens[k].get("refresh_token")]
    missing_zernio = [k for k in ALL_CHANNELS if k not in tokens or not tokens[k].get("zernio_account_id")]
    if missing_oauth:
        raise SystemExit(f"Missing Google OAuth refresh_token for: {missing_oauth}")
    if missing_zernio:
        raise SystemExit(f"Missing Zernio account_id for: {missing_zernio}")
    if not env_map.get("ZERNIO_API_KEY"):
        raise SystemExit("Missing ZERNIO_API_KEY in .env")

    profile_args = ["--profile", profile] if profile else []
    cmd = [
        "modal", "secret", "create", *profile_args, MODAL_SECRET_NAME, "--force",
        f"CLAUDE_CODE_OAUTH_TOKEN={env_map['CLAUDE_CODE_OAUTH_TOKEN']}",
        f"ZERNIO_API_KEY={env_map['ZERNIO_API_KEY']}",
        f"YT_CLIENT_ID={cfg['client_id']}",
        f"YT_CLIENT_SECRET={cfg['client_secret']}",
        f"GPU_WORKER_TOKEN={ensure_gpu_worker_token(env_map)}",
        f"V2_CHANNELS_JSON={json.dumps(tokens)}",
    ]
    for opt in ("ALERT_TO_EMAIL", "ALERT_FROM_EMAIL", "RESEND_API_KEY", "SMTP_USER", "SMTP_APP_PASSWORD"):
        if env_map.get(opt, "").strip():
            cmd.append(f"{opt}={env_map[opt].strip()}")
    subprocess.run(cmd, check=True)
    print(f"Updated Modal secret '{MODAL_SECRET_NAME}' ({len(tokens)} channels).")


def main() -> None:
    p = argparse.ArgumentParser(description="Authorize channels and push Modal secrets.")
    p.add_argument("--auth", nargs="+", help="Channel keys to authorize via Google OAuth")
    p.add_argument("--sync-zernio", action="store_true", help="Match Zernio YouTube accounts into tokens file")
    p.add_argument("--push-modal-secret", action="store_true", help="Push lm-virality-v2-secrets to Modal")
    p.add_argument("--profile", default=os.environ.get("MODAL_PROFILE", ""), help="Optional Modal profile name")
    args = p.parse_args()

    registry = json.loads(REGISTRY_PATH.read_text(encoding="utf-8"))
    tokens = load_tokens()

    if args.auth:
        cfg = load_client()
        for req_key in args.auth:
            mapped_key, entry = authorize_channel(cfg, registry, req_key)
            existing = tokens.get(mapped_key, {})
            if not entry["refresh_token"] and existing.get("refresh_token"):
                entry["refresh_token"] = existing["refresh_token"]
            if existing.get("zernio_account_id"):
                entry["zernio_account_id"] = existing["zernio_account_id"]
            tokens[mapped_key] = entry
            save_tokens(tokens)

    if args.sync_zernio:
        sync_zernio_accounts(tokens, registry)
        save_tokens(tokens)

    if args.push_modal_secret:
        push_modal_secret(profile=args.profile)


if __name__ == "__main__":
    main()
