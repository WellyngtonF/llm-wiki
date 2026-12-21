# The shared MCP token reaches apps without the environment

ADR 0013 gave macOS the shared MCP server and handed its token to the agents through `LLMWIKI_MCP_TOKEN`, exported by a shell-profile block. On macOS an app started from the Dock, by launchd or by T3 Code never reads that profile. Checked on 2026-12-21: the agent processes T3 Code started carried no variable from `~/.zshrc`, so `${LLMWIKI_MCP_TOKEN}` expanded to nothing, the shared server answered 401, and every agent fell back to a stdio server of its own. On Windows the token is a user environment variable that every process inherits, so this is a macOS problem only.

## Decision

- Claude Code reads the token file itself. Its entry carries a `headersHelper`, a shell command Claude Code runs at each connection, which prints `{"Authorization": "Bearer <token>"}` from `run/mcp-http/token` (`mcp_endpoint.claude_headers_helper`). `~/.claude.json` holds the file's path, never the token. The installer registers it with `claude mcp add-json`.
- Codex and Antigravity have no header helper: they take a header only as a literal value or from an environment variable. Their entries therefore carry the token as a static `Authorization: Bearer` header (`mcp_endpoint.token_entries`): `http_headers` in `~/.codex/config.toml`, `serverUrl` and `headers` in each Antigravity `mcp_config.json`. The installer leaves both files readable by the user only (mode 0600).
- The token survives server restarts, so these entries stay valid. A new token, which is minted only when the token file is deleted, needs the installer to run again.
- Antigravity's entry is this vault's own: `install.sh --shared-mcp` replaces the vault's stdio entry, and a shared entry whose token is stale, with the current one. It never replaces an entry that reaches anything else. For Claude Code and Codex an existing entry is left alone and the replacement is printed, as before.
- Codex's `bearer_token_env_var` entry and the profile block stay valid. Windows uses them, and so do agents and tools started from a terminal.
- `codex_memory` and `antigravity_install`, and so `doctor`, take either form of the shared entry as this vault's.

## Consequences

- Two client configuration files now hold a secret. Revises ADR 0008, which promised that no agent configuration file would. The token grants only what any process of this user can already do through the vault, and only on loopback. It does not leave the machine.
- Deleting `run/mcp-http/token` locks Codex and Antigravity out until the installer runs again. Claude Code follows the new token at its next connection.
- Windows and OpenCode are unchanged. OpenCode is not started by T3 Code here, and its `{env:...}` entry works from a terminal.

## Considered Options

- `launchctl setenv` at login: rejected in ADR 0013. It does not survive a reboot, and it races the apps that start at login.
- Make T3 Code pass the variable: rejected. It is another product's behaviour, and it would not fix the Dock or the other launchers.
- Drop the token for loopback: rejected. Any local process, a browser page included, could then call the vault's tools. The Origin and Host checks alone do not stop a non-browser process.
