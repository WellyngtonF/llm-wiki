"""Every Claude profile T3 Code runs is an installation of the vault (ADR 0024)."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import claude_profile_install  # noqa: E402
import doctor  # noqa: E402
import host_transcripts  # noqa: E402
import install_control  # noqa: E402
import integration_hook_config  # noqa: E402
import llm_client  # noqa: E402
import retire_own_call_transcripts  # noqa: E402


def _t3(home: Path, instances: dict[str, object]) -> None:
    settings = home / ".t3" / "userdata" / "settings.json"
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_text(json.dumps({"providerInstances": instances}), encoding="utf-8")


def _claude(home_path: str) -> dict[str, object]:
    return {"driver": "claudeAgent", "config": {"homePath": home_path}}


@pytest.fixture
def home(tmp_path: Path) -> Path:
    directory = tmp_path / "home"
    (directory / ".claude").mkdir(parents=True)
    return directory


@pytest.fixture
def profile(home: Path) -> Path:
    directory = home / ".claude-second"
    directory.mkdir()
    _t3(home, {"default": {"driver": "claudeAgent"}, "second": _claude(str(directory))})
    return directory


# --- which profiles there are -------------------------------------------------


def test_a_profile_is_a_directory_another_claude_instance_names(home: Path) -> None:
    for name in ("one", "two", "codex-home"):
        (home / name).mkdir()
    _t3(
        home,
        {
            "absolute": _claude(str(home / "one")),
            "tilde": _claude("~/two"),
            "same-again": _claude(str(home / "one")),
            "the-default": _claude("~/.claude"),
            "not-created-yet": _claude(str(home / "absent")),
            "relative": _claude("two"),
            "blank": _claude(" "),
            "another-host": {"driver": "codex", "config": {"homePath": str(home / "codex-home")}},
            "broken": "text",
        },
    )

    assert host_transcripts.claude_profiles(home) == [home / "one", home / "two"]


@pytest.mark.parametrize("text", [None, "{", "[]", '{"providerInstances": []}'])
def test_unreadable_t3_settings_name_no_profile(home: Path, text: str | None) -> None:
    _t3(home, {})
    settings = home / host_transcripts.T3_SETTINGS
    settings.unlink() if text is None else settings.write_text(text, encoding="utf-8")

    assert host_transcripts.claude_profiles(home) == []


def test_a_profile_keeps_transcripts_the_vault_may_read(home: Path, profile: Path) -> None:
    """The scheduler has no `CLAUDE_CONFIG_DIR`, and still reads them."""
    assert profile / "projects" in host_transcripts.host_transcript_roots({}, home)


# --- whose account the memory spends --------------------------------------------


def test_a_memory_call_never_spends_a_second_profiles_account(
    home: Path, profile: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(profile))

    assert "CLAUDE_CONFIG_DIR" not in llm_client.provider_environment()
    assert retire_own_call_transcripts.projects_directory() == home / ".claude" / "projects"


def test_a_moved_default_directory_still_reaches_the_memory_call(
    home: Path, profile: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Not a T3 profile: the user's only Claude lives there, and so does its login."""
    moved = home / "moved"
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(moved))

    assert llm_client.provider_environment()["CLAUDE_CONFIG_DIR"] == str(moved)
    assert retire_own_call_transcripts.projects_directory() == moved / "projects"


# --- the install transaction ------------------------------------------------------


def _args(home: Path, tmp_path: Path, **extra: object) -> argparse.Namespace:
    values = {
        "root": ROOT,
        "state_root": tmp_path / "state",
        "uv_path": tmp_path / "uv",
        "home": home,
        "profile": None,
        "powershell_path": None,
        "opencode_plugin": False,
        "claude_settings": True,
        "codex_hooks": False,
        "antigravity_hooks": False,
    }
    return argparse.Namespace(**{**values, **extra})


@pytest.fixture
def only_host_resources(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(install_control, "_base_install_resources", lambda **_kwargs: [])
    monkeypatch.setattr(install_control, "_obsidian_config_exists", lambda _root: False)


def _install(resources: list, state_root: Path) -> dict[str, object]:
    state_root.mkdir(exist_ok=True)
    return install_control.install_resources(
        state_root=state_root,
        vault_root=ROOT,
        release={
            "commit_oid": "a" * 40,
            "project_version": "4.0.0",
            "source_mode": "pinned_remote",
            "uv_lock_sha256": "b" * 64,
            "worktree_clean": True,
        },
        scheduler_backend="cron",
        resources=resources,
        control_version=2,
    )


def test_an_uninstall_takes_the_hooks_back_after_t3_forgot_the_profile(
    home: Path, profile: Path, tmp_path: Path, only_host_resources: None
) -> None:
    theirs = {"theme": "dark"}
    (profile / "settings.json").write_text(json.dumps(theirs), encoding="utf-8")
    args = _args(home, tmp_path)

    manifest = _install(install_control._requested_resources(args, "cron"), args.state_root)

    for directory in (home / ".claude", profile):
        written = json.loads((directory / "settings.json").read_text(encoding="utf-8"))
        assert written["env"]["LLM_WIKI_ROOT"] == str(ROOT)
        assert "SessionEnd" in written["hooks"]

    _t3(home, {})
    recorded = install_control._resources_from_record(args, manifest)
    install_control.uninstall_resources(state_root=args.state_root, resources=recorded)

    left = json.loads((profile / "settings.json").read_text(encoding="utf-8"))
    assert left["theme"] == "dark"
    assert "hooks" not in left and "env" not in left
    assert not (home / ".claude" / "settings.json").exists()


def test_a_profile_joins_an_install_that_already_exists(
    home: Path, tmp_path: Path, only_host_resources: None
) -> None:
    """The rerun that finds a new profile is an update, not a replacement."""
    args = _args(home, tmp_path)
    _install(install_control._requested_resources(args, "cron"), args.state_root)
    second = home / "second"
    second.mkdir()
    _t3(home, {"second": _claude(str(second))})

    requested = install_control._requested_resources(args, "cron")

    assert install_control._outgrown_manifest(args.state_root, requested) is None
    _install(requested, args.state_root)
    assert "SessionEnd" in (second / "settings.json").read_text(encoding="utf-8")


def test_without_claude_no_profile_is_wired(
    home: Path, profile: Path, tmp_path: Path, only_host_resources: None
) -> None:
    args = _args(home, tmp_path, claude_settings=False)

    assert install_control._requested_resources(args, "cron") == []


def test_a_record_whose_id_does_not_name_its_path_is_refused(
    profile: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    resource = {
        "id": integration_hook_config.claude_profile_id(profile),
        "locator": str(tmp_path / "elsewhere" / "settings.json"),
    }
    monkeypatch.setattr(install_control, "_transaction_resources", lambda _record: [resource])

    with pytest.raises(install_control.InstallControlError, match="install_state_schema_invalid"):
        install_control._recorded_claude_profiles({})


# --- the MCP entry ------------------------------------------------------------------

SHARED = {"type": "http", "url": "http://127.0.0.1:47615/mcp", "headersHelper": "true"}


@pytest.fixture
def fake_claude(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A `claude` that writes the entry where the real one would."""
    script = tmp_path / "fake_claude.py"
    script.write_text(
        "import json, os, pathlib, sys\n"
        "assert sys.argv[1:6] == ['mcp', 'add-json', '--scope', 'user', 'llm-wiki']\n"
        "path = pathlib.Path(os.environ['CLAUDE_CONFIG_DIR']) / '.claude.json'\n"
        "value = json.loads(path.read_text()) if path.exists() else {}\n"
        "value.setdefault('mcpServers', {})['llm-wiki'] = json.loads(sys.argv[6])\n"
        "path.write_text(json.dumps(value))\n",
        encoding="utf-8",
    )
    real_run = claude_profile_install.subprocess.run

    def run(command: list[str], **options: object):
        return real_run([sys.executable, str(script), *command[1:]], **options)

    monkeypatch.setattr(claude_profile_install.shutil, "which", lambda _name: "claude")
    monkeypatch.setattr(claude_profile_install.subprocess, "run", run)


@pytest.mark.parametrize("entry", [SHARED, claude_profile_install.stdio_entry(ROOT)])
def test_a_profile_without_the_entry_gets_it_and_keeps_the_rest(
    home: Path, profile: Path, fake_claude: None, entry: dict[str, object]
) -> None:
    (profile / ".claude.json").write_text(json.dumps({"numStartups": 3}), encoding="utf-8")

    result = claude_profile_install.register_all(home, ROOT, entry)

    assert result == {"status": "active", "profiles": [{"path": str(profile), "mcp": "current"}]}
    written = json.loads((profile / ".claude.json").read_text(encoding="utf-8"))
    assert written == {"numStartups": 3, "mcpServers": {"llm-wiki": entry}}


def test_another_vaults_entry_is_left_alone(home: Path, profile: Path, fake_claude: None) -> None:
    text = json.dumps({"mcpServers": {"llm-wiki": {"command": "uv", "args": ["/other"]}}})
    (profile / ".claude.json").write_text(text, encoding="utf-8")

    result = claude_profile_install.register_all(home, ROOT, SHARED)

    assert (result["status"], result["profiles"][0]["mcp"]) == ("conflict", "elsewhere")
    assert (profile / ".claude.json").read_text(encoding="utf-8") == text


def test_without_the_cli_the_missing_entry_is_reported(
    home: Path, profile: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(claude_profile_install.shutil, "which", lambda _name: None)

    result = claude_profile_install.register_all(home, ROOT, SHARED)

    assert (result["status"], result["profiles"][0]["mcp"]) == ("conflict", "missing")


def test_no_profile_is_nothing_to_do(home: Path) -> None:
    assert claude_profile_install.register_all(home, ROOT, SHARED)["status"] == "not_detected"


def test_an_uninstall_names_the_entry_and_the_profile_to_remove_it_from(
    home: Path, profile: Path
) -> None:
    (profile / ".claude.json").write_text(
        json.dumps({"mcpServers": {"llm-wiki": SHARED}}), encoding="utf-8"
    )

    (left,) = install_control.unowned_agent_registrations(home)

    assert left["path"] == str(profile / ".claude.json")
    assert left["remove_with"].startswith("CLAUDE_CONFIG_DIR=")


# --- doctor ------------------------------------------------------------------------


def test_doctor_names_a_profile_without_hooks_or_mcp(home: Path, profile: Path) -> None:
    template = (ROOT / "integrations" / "claude-code" / "settings.json").read_text("utf-8")
    (home / ".claude" / "settings.json").write_text(template, encoding="utf-8")

    def state() -> dict[str, object]:
        return doctor._integration_hosts(ROOT, home, float("inf"))["claude"]

    assert state()["installations"] == [str(profile)]
    (profile / "settings.json").write_text(template, encoding="utf-8")
    assert state()["status"] == "degraded"
    (profile / ".claude.json").write_text(
        json.dumps({"mcpServers": {"llm-wiki": SHARED}}), encoding="utf-8"
    )
    assert state()["status"] == "ok"
