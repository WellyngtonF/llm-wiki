"""The macOS LaunchAgent that runs the one shared MCP server (ADR 0013)."""
from __future__ import annotations

import plistlib
import subprocess
from pathlib import Path

import install_mcp_http_agent as agent
import mcp_endpoint

TOKEN = "s3cr3t-token-value"


def _plist(tmp_path: Path) -> dict:
    rendered = agent.render_plist(
        root=tmp_path / "vault",
        state_root=tmp_path / "vault",
        python=tmp_path / "vault" / ".venv" / "bin" / "python",
        uv_path=tmp_path / "bin" / "uv",
        provider_env={"MEMORY_LLM_PROVIDER": "claude"},
    )
    return plistlib.loads(rendered)


def test_the_agent_starts_at_login_and_only_a_crash_restarts_it(tmp_path):
    job = _plist(tmp_path)
    assert job["Label"] == mcp_endpoint.LAUNCHD_LABEL
    assert job["RunAtLoad"] is True
    # A clean exit is the nightly restart's stop; the nightly starts it again.
    assert job["KeepAlive"] == {"SuccessfulExit": False}


def test_the_agent_runs_the_vault_python_with_ensure(tmp_path):
    arguments = _plist(tmp_path)["ProgramArguments"]
    assert arguments[0].endswith("/.venv/bin/python")
    assert arguments[1].endswith("/scripts/mcp_http.py")
    assert "--ensure" in arguments
    assert "uv" not in Path(arguments[0]).name


def test_the_agent_carries_the_roots_provider_and_the_path_beside_uv(tmp_path):
    environment = _plist(tmp_path)["EnvironmentVariables"]
    vault = str((tmp_path / "vault").resolve())
    assert environment["LLM_WIKI_ROOT"] == vault
    assert environment["LLM_WIKI_STATE_ROOT"] == vault
    assert environment["MEMORY_LLM_PROVIDER"] == "claude"
    assert environment["PATH"].startswith(str((tmp_path / "bin").resolve()))


def test_the_profile_reads_the_token_file_and_never_holds_the_secret(tmp_path):
    token_path = tmp_path / "run" / "mcp-http" / "token"
    block = agent.profile_block(token_path)
    assert str(token_path) in block
    assert mcp_endpoint.TOKEN_ENV in block
    assert TOKEN not in block


def test_the_profile_block_is_written_once_and_removed_cleanly(tmp_path):
    profile = tmp_path / ".zshrc"
    profile.write_text("export KEEP=1\n", encoding="utf-8")
    block = agent.profile_block(tmp_path / "token")

    assert agent.write_profile(profile, block) is True
    assert agent.write_profile(profile, block) is False
    content = profile.read_text(encoding="utf-8")
    assert content.count(agent.PROFILE_START) == 1
    assert content.startswith("export KEEP=1\n")

    assert agent.write_profile(profile, None) is True
    assert profile.read_text(encoding="utf-8") == "export KEEP=1\n"


def test_a_restart_on_macos_kickstarts_the_agent_once_the_old_server_ended(monkeypatch):
    running = iter([True, True, False])
    calls = []
    monkeypatch.setattr(mcp_endpoint, "launchd_job_loaded", lambda: True)
    monkeypatch.setattr(mcp_endpoint, "launchd_job_running", lambda: next(running))
    monkeypatch.setattr(mcp_endpoint.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(
        mcp_endpoint.subprocess,
        "run",
        lambda command, **_kwargs: calls.append(command)
        or subprocess.CompletedProcess(command, 0),
    )

    assert mcp_endpoint._kickstart_launchd_job() is True
    assert calls == [["launchctl", "kickstart", f"{mcp_endpoint.launchd_domain()}/{mcp_endpoint.LAUNCHD_LABEL}"]]


def test_without_the_agent_the_start_falls_back_to_a_detached_server(monkeypatch, tmp_path):
    spawned = []
    monkeypatch.setattr(mcp_endpoint, "_run_scheduled_task", lambda: False)
    monkeypatch.setattr(mcp_endpoint, "launchd_job_loaded", lambda: False)
    monkeypatch.setattr(mcp_endpoint, "server_log_path", lambda: tmp_path / "mcp-http.log")
    monkeypatch.setattr(mcp_endpoint, "_spawn_detached", lambda *args: spawned.append(args) or True)

    assert mcp_endpoint.start_server() == "detached"
    assert len(spawned) == 1


def test_a_job_still_leaving_is_waited_for_before_it_is_loaded_again(monkeypatch, tmp_path):
    answers = iter([5, 5, 0])
    monkeypatch.setattr(agent.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(
        agent, "_launchctl", lambda *command: subprocess.CompletedProcess(command, next(answers), "", "")
    )

    assert agent._bootstrap("gui/501", tmp_path / "job.plist").returncode == 0


def test_a_job_launchd_refuses_for_another_reason_is_reported_at_once(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(
        agent,
        "_launchctl",
        lambda *command: calls.append(command) or subprocess.CompletedProcess(command, 78, "", "bad"),
    )

    assert agent._bootstrap("gui/501", tmp_path / "job.plist").returncode == 78
    assert len(calls) == 1
