"""The shared MCP token reaches apps that never read a shell profile (ADR 0015)."""
from __future__ import annotations

import json
import os
import stat
import subprocess
from pathlib import Path

import antigravity_install as antigravity
import codex_memory
import mcp_endpoint
import pytest

TOKEN = "s3cr3t-Token_value-123"
URL = mcp_endpoint.endpoint_url()
UV = Path("/opt/uv/bin/uv")
posix_only = pytest.mark.skipif(os.name == "nt", reason="the header helper is a POSIX shell command")


def _token_file(tmp_path: Path) -> Path:
    path = tmp_path / "state dir" / "run" / "mcp-http" / "token"
    path.parent.mkdir(parents=True)
    path.write_text(TOKEN + "\n", encoding="utf-8")
    return path


@posix_only
def test_the_claude_helper_prints_the_header_from_the_token_file(tmp_path: Path) -> None:
    helper = mcp_endpoint.claude_headers_helper(_token_file(tmp_path))
    printed = subprocess.run(
        ["sh", "-c", helper], capture_output=True, text=True, check=True, env={}
    ).stdout
    assert json.loads(printed) == {"Authorization": f"Bearer {TOKEN}"}


@posix_only
def test_the_claude_entry_names_the_token_file_and_holds_no_token(tmp_path: Path) -> None:
    token_path = _token_file(tmp_path)
    entry = mcp_endpoint.client_entries(token_path=token_path)["claude"]
    assert entry["type"] == "http" and mcp_endpoint.is_shared_url(entry["url"])
    assert "headers" not in entry
    assert "state dir" in entry["headersHelper"]
    assert TOKEN not in json.dumps(mcp_endpoint.client_entries(token_path=token_path))


def test_only_the_clients_without_a_helper_carry_the_token() -> None:
    entries = mcp_endpoint.token_entries(TOKEN)
    assert entries["codex"] == {"url": URL, "http_headers": {"Authorization": f"Bearer {TOKEN}"}}
    assert entries["antigravity"] == {
        "serverUrl": URL,
        "headers": {"Authorization": f"Bearer {TOKEN}"},
    }


@pytest.mark.parametrize(
    ("headers", "valid"),
    [
        ({"Authorization": f"Bearer {TOKEN}"}, True),
        ({"Authorization": "Bearer "}, False),
        ({"Authorization": f"Basic {TOKEN}"}, False),
        ({"Authorization": f"Bearer {TOKEN}", "X-Extra": "1"}, False),
        (None, False),
    ],
)
def test_a_bearer_header_is_exactly_one_non_empty_token(headers, valid) -> None:
    assert mcp_endpoint.is_bearer_headers(headers) is valid


@pytest.mark.parametrize(
    ("table", "state"),
    [
        ({"url": URL, "http_headers": {"Authorization": f"Bearer {TOKEN}"}}, "equivalent"),
        ({"url": URL, "bearer_token_env_var": mcp_endpoint.TOKEN_ENV}, "equivalent"),
        (
            {
                "url": URL,
                "bearer_token_env_var": mcp_endpoint.TOKEN_ENV,
                "http_headers": {"Authorization": f"Bearer {TOKEN}"},
            },
            "conflict",
        ),
        ({"url": URL, "http_headers": {"Authorization": "Bearer "}}, "conflict"),
        (
            {"url": "http://example.com:47615/mcp", "http_headers": {"Authorization": f"Bearer {TOKEN}"}},
            "conflict",
        ),
        (
            {"url": URL, "http_headers": {"Authorization": f"Bearer {TOKEN}"}, "enabled": False},
            "conflict",
        ),
    ],
)
def test_codex_takes_the_shared_entry_with_either_token_source(tmp_path, table, state) -> None:
    assert codex_memory._mcp_entry_state(table, tmp_path / "vault") == state


def _config(gemini: Path) -> Path:
    return antigravity.mcp_config_path(gemini)


def _write_servers(gemini: Path, servers: dict) -> None:
    path = _config(gemini)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"mcpServers": servers}), encoding="utf-8")


def _servers(gemini: Path) -> dict:
    return json.loads(_config(gemini).read_text(encoding="utf-8"))["mcpServers"]


def _shared(token: str = TOKEN) -> dict:
    return mcp_endpoint.token_entries(token)["antigravity"]


@pytest.mark.parametrize(
    ("entry", "state"),
    [
        (_shared(), "current"),
        ({**_shared(), "serverUrl": "http://example.com:47615/mcp"}, "elsewhere"),
        ({**_shared(), "headers": {}}, "elsewhere"),
        ({**_shared(), "command": "uv"}, "elsewhere"),
    ],
)
def test_antigravity_takes_the_shared_entry_as_current(tmp_path, entry, state) -> None:
    assert antigravity.entry_state(entry, tmp_path / "vault") == state


def test_a_shared_install_writes_the_token_entry_privately(tmp_path: Path) -> None:
    gemini = tmp_path / "gemini"
    _write_servers(gemini, {"other": {"command": "x"}})
    assert antigravity.configure_mcp(gemini, tmp_path / "vault", UV, _shared()) == "current"
    assert _servers(gemini) == {"other": {"command": "x"}, "llm-wiki": _shared()}
    if os.name != "nt":
        assert stat.S_IMODE(_config(gemini).stat().st_mode) == 0o600


def test_a_shared_install_replaces_this_vaults_own_entries_only(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    own_stdio = antigravity.expected_entry(vault, UV)
    stale = _shared("an-old-token")
    foreign = {"command": "uv", "args": ["run", "elsewhere.py"]}
    for name, entry, expected in (
        ("stdio", own_stdio, _shared()),
        ("stale", stale, _shared()),
        ("foreign", foreign, foreign),
    ):
        gemini = tmp_path / name
        _write_servers(gemini, {"llm-wiki": entry})
        antigravity.configure_mcp(gemini, vault, UV, _shared())
        assert _servers(gemini)["llm-wiki"] == expected, name


def test_a_per_session_install_keeps_a_shared_entry(tmp_path: Path) -> None:
    gemini = tmp_path / "gemini"
    _write_servers(gemini, {"llm-wiki": _shared()})
    assert antigravity.configure_mcp(gemini, tmp_path / "vault", UV) == "current"
    assert _servers(gemini)["llm-wiki"] == _shared()


def test_the_shared_install_needs_a_minted_token(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(mcp_endpoint, "default_token_path", lambda: tmp_path / "missing")
    with pytest.raises(SystemExit, match="no token yet"):
        antigravity._shared_entry()


def test_install_sh_registers_no_client_that_waits_for_the_environment() -> None:
    install_sh = (Path(__file__).resolve().parent.parent / "install.sh").read_text(encoding="utf-8")
    assert "Authorization: Bearer ${LLMWIKI_MCP_TOKEN}" not in install_sh
    assert 'bearer_token_env_var = "LLMWIKI_MCP_TOKEN"' not in install_sh
    assert 'http_headers = { Authorization = \\"Bearer $LLMWIKI_MCP_TOKEN\\" }' in install_sh
    assert 'chmod 600 "$config"' in install_sh
    assert "claude mcp add-json --scope user llm-wiki" in install_sh
    assert "ANTIGRAVITY_SHARED_ARGS+=(--shared)" in install_sh
