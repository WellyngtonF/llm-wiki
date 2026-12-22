# Every Claude profile is an installation

T3 Code can run Claude Code under a second account. The provider instance names a directory of its own (`homePath`), and Claude Code reads its settings, MCP servers, instructions and transcripts from there and from nowhere else. The installer, the doctor and the transcript roots knew only `~/.claude`. So a second profile had no hooks and no MCP server: its sessions left no record, its agents could not ask the memory, nothing reported it, and Claude Code deletes a transcript 30 days after its last use.

## Decision

- **A Claude profile is `~/.claude` or any directory a T3 Code `claudeAgent` instance names as its `homePath`** (`host_transcripts.claude_profiles`, read from `~/.t3/userdata/settings.json`). Each one is wired like the default.
- **Everything in a profile is captured.** There is no filter by project or account. A session outside a registered project is kept without a project, as in the default profile.
- **The memory's own model calls stay on the default profile's account.** A hook inherits the `CLAUDE_CONFIG_DIR` of the session that fired it; when that names a second profile, the provider call drops it. A `CLAUDE_CONFIG_DIR` that is not a T3 Code profile is still passed on: it is where the user's only Claude lives, login included.
- **Each profile's hooks are a resource of their own**, `claude-profile-settings-<digest of the path>`. The path is in the record's locator, so an uninstall takes the hooks back even after T3 Code forgot the profile.
- **The MCP entry is added by Claude's own CLI** (`scripts/claude_profile_install.py`), because `<profile>/.claude.json` is Claude Code's live state. It never replaces another entry, and an uninstall names it instead of removing it.
- **Doctor checks each extra profile for the hooks and the MCP entry.**

The importer of past transcripts (`backfill_sessions.py`) changes with it, because it is how a profile's earlier sessions are recovered:

- It reads a transcript whole. It used to stop at 8 MB, and most of a large transcript is tool output that the record drops anyway.
- A conversation longer than one record becomes several: `<session>`, `<session>-part-02`, and so on.
- It skips subagent transcripts. They carry their parent's session id and sort before it, so a subagent's record took the parent's place.
- It names the registered project, also for a T3 Code worktree that no longer exists, by the checkout name in its path.

## Consequences

- A profile created after the install has no hooks until the installer runs again; doctor reports it as degraded.
- The user's instruction file (`CLAUDE.md`) and skills of a profile are not touched. They are the user's, in every profile.
- The knowledge of both accounts is in one vault, and the default account's model reads it when it compiles.

## Considered Options

- A list of profile directories in an environment variable: rejected. T3 Code already has the list, and a second one would go stale.
- Wire the directory in the installer's own `CLAUDE_CONFIG_DIR`: rejected. The same install run from two terminals would ask for different resources.
- Capture only registered projects from a second profile: rejected by the owner.
- Let each profile's account pay for its own sessions: rejected. The nightly, which does most of the work, belongs to no session.
