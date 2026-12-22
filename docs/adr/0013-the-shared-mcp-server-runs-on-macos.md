# The shared MCP server runs on macOS

ADR 0008 put one shared MCP server in front of every agent, but only Windows had a way to start it. `install.sh` had none, so on macOS every agent session still started its own stdio `mcp_server.py`, and each one warmed the encoder and the reranker on its own. Measured on 2026-12-21 on a 24 GB Mac: four sessions held four servers of about 1 GB resident each (1.9 GB with the compressed and swapped part), the largest consumer on the machine, and the swap was nearly full. So macOS now gets the same shared server, started the macOS way.

## Decision

- A user LaunchAgent, `io.github.ekgardt.llm-wiki.mcp-http` (`scripts/install_mcp_http_agent.py`), plays the part of the `LLMWiki-McpHttp` logon task. It runs `scripts/mcp_http.py --ensure` with the vault's own Python at login (`RunAtLoad`), so no `uv` process stays beside it. Its output goes to `logs/mcp-http.log`.
- launchd restarts it after a crash and not after a clean stop (`KeepAlive` = `SuccessfulExit: false`). A clean stop is the nightly restart: `mcp_endpoint.start_server` waits for the old process to end and then runs `launchctl kickstart`, as it runs `schtasks /Run` on Windows.
- The token stays in `run/mcp-http/token`. A marked block in the shell profile (`# >>> LLM-Wiki shared MCP >>>`) exports `LLMWIKI_MCP_TOKEN` by reading that file, so the profile holds a path, never the secret. The block is separate from the installer-owned block, which the install transaction verifies line by line.
- `install.sh --shared-mcp` installs the agent, writes the profile block and registers the HTTP entry for an agent that has none (Claude Code, Codex, OpenCode). For an existing per-session Claude Code or Codex entry it prints the replacement, as `install.ps1 -SharedMcp` does. `claude_mcp_state` reads an entry with the shared URL as active.
- Opt-in, as on Windows. Without `--shared-mcp` nothing changes.

## Consequences

- The LaunchAgent is a persistent process: the one ADR 0008 approved, now on a second platform. It answers MCP calls and, since 2026-12-22, the compile's request for query vectors (ADR 0016), and nothing else.
- The LaunchAgent is not part of the install ownership transaction (`run/install/`). Like the Windows task, it is installed and removed by its own script (`install_mcp_http_agent.py install|status|uninstall`).
- Until 2026-12-21 agents read the token from the environment. An app started from the Dock or by T3 Code never saw it, so ADR 0015 hands the token to Claude Code, Codex and Antigravity without the environment. The profile block now serves terminal tools.
- Linux has no equivalent yet; `--shared-mcp` refuses on Linux.

## Considered Options

- Put the LaunchAgent in the install transaction beside the nightly and weekly jobs: rejected for now. That transaction verifies a fixed scheduler projection, and an opt-in third job would change its contract for every install.
- `KeepAlive: true`: rejected. After the nightly's clean stop, launchd and the nightly would both start a server; `--ensure` makes one of them exit, and launchd would then restart that one every ten seconds.
- `launchctl setenv` for the token: rejected. It does not survive a reboot, and a job that sets it at login races the apps that start at login.
