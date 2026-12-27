#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
import shlex
import sys
from pathlib import Path


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Bridge host session IDs into Agent Memory commands.")
    parser.add_argument("--actor", choices=("claude",), default="claude")
    return parser.parse_args()


def read_payload() -> dict[str, object]:
    try:
        payload = json.load(sys.stdin)
    except (json.JSONDecodeError, OSError):
        return {}
    return payload if isinstance(payload, dict) else {}


def main() -> int:
    args = parse_args()
    payload = read_payload()
    session_id = str(payload.get("session_id") or "").strip()
    raw_env_file = os.environ.get("CLAUDE_ENV_FILE", "").strip()
    if args.actor != "claude" or not session_id or not raw_env_file:
        print("agent memory session bridge requires session_id and CLAUDE_ENV_FILE", file=sys.stderr)
        return 1
    env_file = Path(raw_env_file).expanduser()
    try:
        with env_file.open("a", encoding="utf-8") as handle:
            handle.write(f"export AGENT_MEMORY_SESSION_ID={shlex.quote(session_id)}\n")
            handle.write(f"export CLAUDE_SESSION_ID={shlex.quote(session_id)}\n")
            handle.write("unset CODEX_THREAD_ID\n")
    except OSError as exc:
        print(f"agent memory session bridge failed: {exc}", file=sys.stderr)
        return 1
    _auto_pull_at_session_start()
    return 0


def _auto_pull_at_session_start() -> None:
    try:
        scripts_root = Path(__file__).resolve().parents[1] / "scripts"
        if str(scripts_root) not in sys.path:
            sys.path.insert(0, str(scripts_root))
        from agent_memory_sync import (
            is_auto_pull_enabled,
            pull_vault,
            resolve_sync_roots,
            sync_timeout_seconds,
        )

        if not is_auto_pull_enabled():
            return
        repo_root, vault_root, config_root = resolve_sync_roots(
            Path(__file__).resolve().parents[1] / "templates" / "vault"
        )
        pull_vault(
            repo_root,
            vault_root,
            config_root,
            timeout=min(sync_timeout_seconds(), 6),
        )
    except Exception:
        return


if __name__ == "__main__":
    raise SystemExit(main())
