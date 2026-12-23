"""Which Codex hook commands belong to llm-wiki: one definition (#24, C2).

The installer's ownership merge (`codex_memory`) and the doctor's runtime
verification (`doctor`) ask the same question of a Codex hook command; two
answers would let the installer write a hook the doctor then calls foreign.
A command is ours when it names one of our scripts and ends with that
script's argument tail: the lifecycle hook, the graph hint and reminder, and
the prompt and edit capture (docs/research/2026-09-11-codex-leaves-breadcrumbs-too.md).
"""

from __future__ import annotations

import shlex
from collections.abc import Mapping
from pathlib import Path

OUR_CODEX_COMMANDS = (
    ("codex_memory.py", " hook"),
    ("graph_hint.py", " --source codex"),
    ("integration_adapter.py", " --source codex --event user_prompt"),
    ("integration_adapter.py", " --source codex --event post_tool_use"),
)
OUR_CODEX_SCRIPTS = tuple(dict.fromkeys(script for script, _ending in OUR_CODEX_COMMANDS))


def is_our_codex_command(command: object) -> bool:
    if not isinstance(command, str):
        return False
    tail = command.rstrip()
    return any(script in tail and tail.endswith(ending) for script, ending in OUR_CODEX_COMMANDS)


def rendered_codex_command(
    command: str, root: Path, state_root: Path, uv_path: Path, provider: Mapping[str, str]
) -> str:
    """The template's POSIX command with everything it needs spelled out.

    Codex runs a hook with `$SHELL -lc`. A login shell does not read `.zshrc`, and an
    app started from the Dock, T3 Code included, never read it either: `$LLM_WIKI_ROOT`
    was empty there and every hook failed. The installer writes this form and the
    doctor recognises it, so there is one spelling.
    """
    roots = [f"LLM_WIKI_ROOT={root}", f"LLM_WIKI_STATE_ROOT={state_root}"]
    choices = [f"{name}={value}" for name, value in provider.items()]
    prefix = shlex.join(["env", *roots, *choices, str(uv_path)])
    rendered = command.removeprefix("uv ").replace('"$LLM_WIKI_ROOT"', shlex.quote(str(root)))
    for name in OUR_CODEX_SCRIPTS:
        script = shlex.quote(str(root / "scripts" / name))
        rendered = rendered.replace(f'"$LLM_WIKI_ROOT/scripts/{name}"', script)
    return f"{prefix} {rendered}"


def carried_environment(command: str) -> dict[str, str]:
    """The assignments a rendered command starts with; empty for any other command."""
    try:
        words = shlex.split(command)
    except ValueError:
        return {}
    found: dict[str, str] = {}
    for word in words[1:] if words[:1] == ["env"] else []:
        name, assigned, value = word.partition("=")
        if not assigned:
            break
        found[name] = value
    return found
