"""Install the macOS LaunchAgent that runs the one shared MCP server (ADR 0013).

The macOS counterpart of `install-mcp-http-task.ps1` (ADR 0008). One user
LaunchAgent, `io.github.ekgardt.llm-wiki.mcp-http`, starts
`scripts/mcp_http.py --ensure` at login with the vault's own Python, so no `uv`
process stays beside it. launchd starts it again after a crash (a non-zero
exit) but not after a clean stop: the nightly restart stops it through
`/admin/shutdown` and starts it with `launchctl kickstart`
(`mcp_endpoint.start_server`).

`install` also writes a marked block into the shell profile that exports
`LLMWIKI_MCP_TOKEN` by reading `run/mcp-http/token`, so the profile holds a
path, never the secret. Nothing here changes an agent's MCP configuration;
`install.sh --shared-mcp` does that.

Usage:
    uv run --locked --no-sync python scripts/install_mcp_http_agent.py install --profile ~/.zshrc
    uv run --locked --no-sync python scripts/install_mcp_http_agent.py status
    uv run --locked --no-sync python scripts/install_mcp_http_agent.py uninstall --profile ~/.zshrc
"""
from __future__ import annotations

import argparse
import json
import os
import plistlib
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import mcp_endpoint  # noqa: E402
from mcp_endpoint import DEFAULT_PORT, LAUNCHD_LABEL, TOKEN_ENV  # noqa: E402

PROFILE_START = "# >>> LLM-Wiki shared MCP >>>"
PROFILE_END = "# <<< LLM-Wiki shared MCP <<<"
# The PATH launchd gives a job whose EnvironmentVariables set none (launchd.plist(5)).
LAUNCHD_DEFAULT_PATH = "/usr/bin:/bin:/usr/sbin:/sbin"
# What `launchctl bootstrap` answers while the job it replaces is still ending.
_LAUNCHD_IO_ERROR = 5


def plist_path(home: Path) -> Path:
    return Path(home) / "Library" / "LaunchAgents" / f"{LAUNCHD_LABEL}.plist"


def render_plist(
    *,
    root: Path,
    state_root: Path,
    python: Path,
    uv_path: Path,
    provider_env: dict[str, str],
    port: int = DEFAULT_PORT,
) -> bytes:
    from installer_config import scheduled_path

    root = Path(root).resolve()
    state_root = Path(state_root).resolve()
    log_path = state_root / "logs" / "mcp-http.log"
    value = {
        "EnvironmentVariables": {
            "LLM_WIKI_ROOT": str(root),
            "LLM_WIKI_STATE_ROOT": str(state_root),
            **provider_env,
            # The compile tool calls a provider CLI, and those live beside uv.
            "PATH": scheduled_path(uv_path, LAUNCHD_DEFAULT_PATH),
        },
        # Restart after a crash, never after a clean stop: a clean stop is the
        # nightly restart, which starts the server itself once the old one ended.
        "KeepAlive": {"SuccessfulExit": False},
        "Label": LAUNCHD_LABEL,
        "ProgramArguments": [
            str(python),
            str(root / "scripts" / "mcp_http.py"),
            "--ensure",
            "--port",
            str(port),
            "--log-file",
            str(log_path),
        ],
        "RunAtLoad": True,
        # Errors before the server redirects its own output still land here.
        "StandardErrorPath": str(log_path),
        "StandardOutPath": str(log_path),
        "WorkingDirectory": str(root),
    }
    return plistlib.dumps(value, fmt=plistlib.FMT_XML, sort_keys=True)


def profile_block(token_path: Path) -> str:
    quoted = shlex.quote(str(token_path))
    return "\n".join(
        (
            PROFILE_START,
            f'[ -r {quoted} ] && export {TOKEN_ENV}="$(cat {quoted})"',
            PROFILE_END,
        )
    )


def _without_block(content: str) -> str:
    start = content.find(PROFILE_START)
    if start < 0:
        return content
    end = content.find(PROFILE_END, start)
    if end < 0:
        raise SystemExit(f"profile has {PROFILE_START!r} without its end marker; fix it by hand")
    end += len(PROFILE_END)
    if content[end : end + 1] == "\n":
        end += 1
    return content[:start] + content[end:]


def write_profile(profile: Path, block: str | None) -> bool:
    """Put the block in (or take it out); True when the file changed."""
    current = profile.read_text(encoding="utf-8") if profile.exists() else ""
    updated = _without_block(current)
    if block is not None:
        if updated and not updated.endswith("\n"):
            updated += "\n"
        updated += block + "\n"
    if updated == current:
        return False
    if profile.exists():
        shutil.copy2(profile, profile.with_name(profile.name + ".bak"))
    profile.write_text(updated, encoding="utf-8")
    return True


def _launchctl(*arguments: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["launchctl", *arguments], capture_output=True, text=True, check=False
    )


def _bootstrap(domain: str, target: Path) -> subprocess.CompletedProcess:
    """Load the job, waiting out a `bootout` that returned before the job was gone."""
    deadline = time.monotonic() + mcp_endpoint.STOP_WAIT_SECONDS
    while True:
        loaded = _launchctl("bootstrap", domain, str(target))
        if loaded.returncode != _LAUNCHD_IO_ERROR or time.monotonic() >= deadline:
            return loaded
        time.sleep(0.5)


def _require_macos() -> None:
    if sys.platform != "darwin":
        raise SystemExit("the shared MCP LaunchAgent is macOS only; Windows uses install-mcp-http-task.ps1")


def install(profile: Path, port: int) -> dict:
    _require_macos()
    from integration_hook_config import provider_environment
    from memory_state import ROOT, STATE_ROOT

    uv = shutil.which("uv")
    if uv is None:
        raise SystemExit("uv is not on PATH")
    token_path = mcp_endpoint.default_token_path()
    # Mint the token now, so the profile has something to read before the
    # server's first start.
    subprocess.run(
        [sys.executable, str(Path(__file__).resolve().parent / "mcp_http.py"), "--print-token"],
        capture_output=True,
        check=True,
    )
    target = plist_path(Path.home())
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(
        render_plist(
            root=Path(ROOT),
            state_root=Path(STATE_ROOT),
            # Not resolved: the venv's `python` symlink is what selects the venv.
            python=Path(sys.executable),
            uv_path=Path(uv),
            provider_env=provider_environment(),
            port=port,
        )
    )
    domain = mcp_endpoint.launchd_domain()
    if mcp_endpoint.launchd_job_loaded():
        _launchctl("bootout", f"{domain}/{LAUNCHD_LABEL}")
    loaded = _bootstrap(domain, target)
    if loaded.returncode != 0:
        raise SystemExit(f"launchctl bootstrap failed: {loaded.stderr.strip()}")
    write_profile(Path(profile).expanduser(), profile_block(token_path))
    return {"status": "installed", "plist": str(target), "url": mcp_endpoint.endpoint_url(port=port)}


def uninstall(profile: Path | None) -> dict:
    _require_macos()
    if mcp_endpoint.launchd_job_loaded():
        _launchctl("bootout", f"{mcp_endpoint.launchd_domain()}/{LAUNCHD_LABEL}")
    plist_path(Path.home()).unlink(missing_ok=True)
    if profile is not None:
        write_profile(Path(profile).expanduser(), None)
    return {"status": "removed"}


def status(port: int) -> dict:
    return {
        "loaded": mcp_endpoint.launchd_job_loaded(),
        "running": mcp_endpoint.launchd_job_running(),
        "holder": mcp_endpoint.holder_identity(port=port),
        "token_in_environment": bool(os.environ.get(TOKEN_ENV)),
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("action", choices=("install", "uninstall", "status"))
    parser.add_argument("--profile", default=None, help="shell profile for the token export")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    arguments = parser.parse_args(argv)
    if arguments.action == "install":
        if arguments.profile is None:
            parser.error("install requires --profile")
        outcome = install(Path(arguments.profile), arguments.port)
    elif arguments.action == "uninstall":
        outcome = uninstall(Path(arguments.profile) if arguments.profile else None)
    else:
        outcome = status(arguments.port)
    print(json.dumps(outcome))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
