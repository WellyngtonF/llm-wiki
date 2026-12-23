"""A long list of open blockers does not cost a session its memory.

Every failed command is an open blocker, and the handoff carried all of them as one
mandatory item. About twenty were enough to pass the SessionStart budget, and the
session then got a budget failure instead of its context.
"""

from __future__ import annotations

import sys
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from context_budget import ContextItem  # noqa: E402
from integration_adapter import _append_context, _derived_blocker  # noqa: E402
from project_journal import (  # noqa: E402
    HANDOFF_BLOCKER_BYTES,
    ProjectProjection,
    build_handoff,
    build_handoff_items,
)


def _failures(count: int) -> dict[str, str]:
    return {
        f"failed:Bash:command {index:03d} {'x' * 60}": f"Bash failed: run {index:03d} {'y' * 200}"
        for index in range(count)
    }


def _blockers_text(blockers: dict[str, str]) -> str:
    items = build_handoff_items(
        ProjectProjection(project="demo", blockers=blockers, last_applied_sequence=1)
    )
    return next(item.text for item in items if item.priority_class == "blocker")


def _guardrails() -> ContextItem:
    text = "## Guard rails\n" + "g" * 2800
    return ContextItem(
        item_id="session:guardrails",
        text=text,
        source="session",
        priority=1,
        relevance=1.0,
        confidence="high",
        freshness="fresh",
        token_cost=len(text),
        mandatory=True,
        representation="l1",
        parent_id="session-start",
        priority_class="safety",
    )


def test_a_hundred_failed_commands_still_leave_the_session_its_context() -> None:
    projection = ProjectProjection(
        project="demo",
        current_task={"task": "Keep the memory"},
        blockers=_failures(100),
        last_applied_sequence=1,
    )

    context = _append_context([_guardrails()], build_handoff_items(projection))

    assert "Context budget failure" not in context
    assert "## Guard rails" in context
    assert "Keep the memory" in context
    assert "run 099" in context
    assert "mandatory_" not in build_handoff(projection)


def test_the_newest_failures_are_shown_and_the_rest_are_counted() -> None:
    text = _blockers_text(_failures(40))
    lines = text.splitlines()
    shown = [line for line in lines if line.startswith("- `failed:")]

    assert len(text.encode()) <= HANDOFF_BLOCKER_BYTES + 120
    assert "run 039" in shown[-1]
    assert "run 000" not in text
    assert lines[-1] == f"- Not shown: {40 - len(shown)} more, in this project's `journal.md`."


def test_a_recorded_blocker_is_not_hidden_by_newer_failed_commands() -> None:
    text = _blockers_text({"release": "Waiting for the owner", **_failures(40)})

    assert "- `release`: Waiting for the owner" in text
    assert "run 039" in text


def test_a_list_that_fits_is_shown_whole_and_in_order() -> None:
    blockers = {"failed:Bash:make": "Bash failed: make", "a": "first", "b": "second"}

    assert _blockers_text(blockers) == (
        "## Blockers\n- `failed:Bash:make`: Bash failed: make\n- `a`: first\n- `b`: second"
    )


def test_one_blocker_over_the_bound_is_still_shown() -> None:
    text = _blockers_text({"big": "z" * (HANDOFF_BLOCKER_BYTES + 1)})

    assert text == f"## Blockers\n- `big`: {'z' * (HANDOFF_BLOCKER_BYTES + 1)}"


def test_the_failure_the_adapter_derives_is_the_kind_the_handoff_ranks_last() -> None:
    from types import SimpleNamespace

    from project_journal import FAILED_COMMAND_PREFIX

    [operation] = _derived_blocker(
        SimpleNamespace(severity="error"),
        {"tool_name": "Bash", "tool_input": {"command": "make"}},
        "2026-12-23T00:00:00+00:00",
    )

    assert operation["id"].startswith(FAILED_COMMAND_PREFIX)
