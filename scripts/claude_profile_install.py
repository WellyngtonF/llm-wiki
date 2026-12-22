#!/usr/bin/env python3
"""Give every extra Claude profile the vault's MCP server (ADR 0024).

A profile is a Claude configuration directory T3 Code runs under a second account
(`host_transcripts.claude_profiles`). Its hooks are owned by the install control
plane, like `~/.claude`'s. The MCP entry lives in `<profile>/.claude.json`, which is
Claude Code's live state: it is only read here, and Claude's own CLI writes it. An
entry someone else put there is never replaced, and an uninstall names ours
(`unowned_agent_registrations`).
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

SERVER_NAME = "llm-wiki"
REGISTER_SECONDS = 60


def stdio_entry(root: Path) -> dict[str, Any]:
    """The entry `claude mcp add` writes for `~/.claude`: this session's own server."""
    from antigravity_install import server_args

    return {"type": "stdio", "command": "uv", "args": server_args(root)}


def entry_state(entry: object, root: Path) -> str:
    """`current` when the entry starts this vault's server or reaches the shared one."""
    from mcp_endpoint import is_shared_url

    if entry is None:
        return "missing"
    if not isinstance(entry, Mapping):
        return "elsewhere"
    args = entry.get("args")
    starts_ours = isinstance(args, list) and str(root) in args
    return "current" if starts_ours or is_shared_url(entry.get("url")) else "elsewhere"


def mcp_state(profile: Path, root: Path) -> str:
    """`current`, `missing`, `elsewhere`, or `invalid` for one profile."""
    path = Path(profile) / ".claude.json"
    try:
        document = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        return entry_state(document.get("mcpServers", {}).get(SERVER_NAME), root)
    except (OSError, ValueError, AttributeError):
        return "invalid"


def register(profile: Path, root: Path, entry: Mapping[str, Any]) -> str:
    """Ask Claude's CLI to add the entry when the profile has none."""
    state = mcp_state(profile, root)
    claude = shutil.which("claude")
    if state != "missing" or claude is None:
        return state
    command = [claude, "mcp", "add-json", "--scope", "user", SERVER_NAME, json.dumps(dict(entry))]
    try:
        subprocess.run(
            command,
            env={**os.environ, "CLAUDE_CONFIG_DIR": str(profile)},
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=REGISTER_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return state
    return mcp_state(profile, root)


def register_all(home: Path, root: Path, entry: Mapping[str, Any]) -> dict[str, object]:
    from host_transcripts import claude_profiles

    results = [
        {"path": str(profile), "mcp": register(profile, root, entry)}
        for profile in claude_profiles(home)
    ]
    if not results:
        status = "not_detected"
    elif all(item["mcp"] == "current" for item in results):
        status = "active"
    else:
        status = "conflict"
    return {"status": status, "profiles": results}


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--home", type=Path, required=True)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument(
        "--shared", action="store_true", help="reach the one shared HTTP server instead"
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    from mcp_endpoint import client_entries

    args = _parser().parse_args(argv)
    root = args.root.resolve()
    entry = client_entries()["claude"] if args.shared else stdio_entry(root)
    print(json.dumps(register_all(args.home.resolve(), root, entry), sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
