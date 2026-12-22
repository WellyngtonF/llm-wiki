"""A writer that died frees its lock at once; everybody else keeps the old rule.

The hosts kill a hook that ran too long. A hook killed inside a write left the one
Markdown writer gate shut until its 30 s lease lapsed, longer than any other hook
may live. See `docs/adr/0023-a-dead-writer-frees-its-lock-at-once.md`.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import markdown_transaction  # noqa: E402
import operational_ownership as ownership  # noqa: E402
import process_liveness  # noqa: E402
from project_journal import ProjectLeaseBusy, ProjectStore  # noqa: E402

NOW = datetime(2026, 12, 22, 12, tzinfo=timezone.utc)
IN_PROCESS = ("capture", "markdown-writer", "project")
MAY_LEAVE_CHILDREN = ("queue-worker", "doctor", "lsp", "queue-operator", "repair")

one_process_table = pytest.mark.skipif(
    sys.platform not in {"darwin", "win32"},
    reason="only here does a missing process prove the owner dead by itself",
)


def _candidate(state_root: Path) -> Path:
    return state_root / "run" / "markdown-transactions-v3.candidate.sqlite3"


def _coordinator(state_root: Path):
    if not _candidate(state_root).exists():
        markdown_transaction.initialize_coordinator_v3_candidate(
            _candidate(state_root), source_v2=None
        )
    return markdown_transaction.MarkdownCoordinator._from_v3_candidate(
        _candidate(state_root), state_root=state_root
    )


def _held_registry(
    state_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    role: str,
    *,
    state: str,
    system: str = "Darwin",
    identity: str = "darwin:1:0",
) -> ownership.OwnershipRegistry:
    """A registry whose (role, scope) is held under a lease that has not lapsed."""
    _coordinator(state_root)
    process = ownership.ProcessIdentity(pid=31001, start_identity=identity)
    monkeypatch.setattr(ownership, "current_process_identity", lambda: process)
    monkeypatch.setattr(process_liveness, "_platform_system", lambda: system)
    registry = ownership.OwnershipRegistry(
        state_root, clock=lambda: NOW, process_probe=lambda _identity: state
    )
    registry.acquire(role, scope="held", actor_id="first", token="first")
    return registry


def _refusal(registry: ownership.OwnershipRegistry, role: str) -> str:
    with pytest.raises(ownership.OperationalOwnershipError) as error:
        registry.acquire(role, scope="held", actor_id="second", token="second")
    return error.value.code


@pytest.mark.parametrize("role", IN_PROCESS)
@pytest.mark.parametrize(
    ("system", "identity"), [("Darwin", "darwin:1:0"), ("Windows", "windows:7")]
)
def test_a_dead_in_process_owner_is_taken_over_inside_its_lease(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    role: str,
    system: str,
    identity: str,
) -> None:
    registry = _held_registry(
        tmp_path, monkeypatch, role, state="dead", system=system, identity=identity
    )

    successor = registry.acquire(role, scope="held", actor_id="second", token="second")

    assert (successor.token, successor.epoch) == ("second", 2)


@pytest.mark.parametrize("state", ["alive", "unknown"])
def test_an_owner_not_proved_dead_is_only_busy_inside_its_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    """`owner_busy` is what a waiter waits out; `owner_liveness_unknown` ends its wait."""
    registry = _held_registry(tmp_path, monkeypatch, "markdown-writer", state=state)

    assert _refusal(registry, "markdown-writer") == "owner_busy"


@pytest.mark.parametrize("role", MAY_LEAVE_CHILDREN)
def test_an_owner_that_may_leave_children_keeps_its_whole_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, role: str
) -> None:
    registry = _held_registry(tmp_path, monkeypatch, role, state="dead")

    assert _refusal(registry, role) == "owner_busy"


@pytest.mark.parametrize(
    ("system", "identity"),
    [
        ("Linux", "linux:00000000-0000-0000-0000-000000000000:5"),
        ("Darwin", "linux:00000000-0000-0000-0000-000000000000:5"),
        ("Linux", "darwin:1:0"),
    ],
    ids=("linux-container", "container-seen-from-its-host", "host-seen-from-a-container"),
)
def test_a_process_this_system_may_not_see_keeps_its_whole_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, system: str, identity: str
) -> None:
    registry = _held_registry(
        tmp_path,
        monkeypatch,
        "markdown-writer",
        state="dead",
        system=system,
        identity=identity,
    )

    assert _refusal(registry, "markdown-writer") == "owner_busy"


_CHILD = """
import sys, time
from pathlib import Path
sys.path.insert(0, {scripts!r})
import markdown_transaction
from project_journal import ProjectStore
state_root = Path(sys.argv[1])
coordinator = markdown_transaction.MarkdownCoordinator._from_v3_candidate(
    state_root / "run" / "markdown-transactions-v3.candidate.sqlite3",
    state_root=state_root,
)
"""
_HOLD_THE_GATE = """
with coordinator.writer_gate():
    print("held", flush=True)
    time.sleep(60)
"""
_HOLD_THE_PROJECT = """
store = ProjectStore._from_v3_candidate(state_root / "vault", state_root=state_root)
lease = store.acquire_lease("demo", "agent-a")
if sys.argv[2] == "gate":
    gate = coordinator.writer_gate(owner=lease._ownership)
    gate.__enter__()
print("held", flush=True)
time.sleep(60)
"""
_CHECKPOINT = """
import json
store = ProjectStore._from_v3_candidate(state_root / "vault", state_root=state_root)
store.checkpoint("demo", json.loads(sys.argv[2]), "agent-a")
"""


def _child(state_root: Path, body: str, *arguments: str, **environment: str):
    return subprocess.Popen(
        [
            sys.executable,
            "-c",
            _CHILD.format(scripts=str(SCRIPTS_DIR)) + body,
            str(state_root),
            *arguments,
        ],
        stdout=subprocess.PIPE,
        text=True,
        env={**os.environ, **environment},
    )


def _kill_while_it_holds(state_root: Path, body: str, *arguments: str) -> None:
    child = _child(state_root, body, *arguments)
    try:
        assert child.stdout is not None
        assert child.stdout.readline().strip() == "held"
    finally:
        child.kill()
        child.wait(timeout=30)
        child.stdout.close()


def _store(state_root: Path) -> ProjectStore:
    vault = state_root / "vault"
    (vault / "knowledge" / "projects").mkdir(parents=True, exist_ok=True)
    return ProjectStore._from_v3_candidate(vault, state_root=state_root)


@one_process_table
def test_the_next_writer_enters_the_gate_of_a_killed_one(tmp_path: Path) -> None:
    coordinator = _coordinator(tmp_path)
    _kill_while_it_holds(tmp_path, _HOLD_THE_GATE)

    with coordinator.writer_gate(wait_seconds=2) as lease:
        assert lease.epoch == 2


@one_process_table
@pytest.mark.parametrize("held", ["gate", "lease"])
def test_a_killed_checkpoint_frees_its_project_and_the_gate(
    tmp_path: Path, held: str
) -> None:
    coordinator = _coordinator(tmp_path)
    store = _store(tmp_path)
    _kill_while_it_holds(tmp_path, _HOLD_THE_PROJECT, held)

    with coordinator.writer_gate(wait_seconds=2):
        pass
    lease = store.acquire_lease("demo", "agent-b")

    assert lease.epoch == 2


def test_a_running_process_keeps_its_project_and_the_gate(tmp_path: Path) -> None:
    coordinator = _coordinator(tmp_path)
    store = _store(tmp_path)
    child = _child(tmp_path, _HOLD_THE_PROJECT, "gate")
    try:
        assert child.stdout is not None
        assert child.stdout.readline().strip() == "held"
        with pytest.raises(TimeoutError):
            with coordinator.writer_gate(wait_seconds=0.3):
                pass
        with pytest.raises(ProjectLeaseBusy):
            store.acquire_lease("demo", "agent-b")
    finally:
        child.kill()
        child.wait(timeout=30)
        child.stdout.close()


def _event(name: str) -> dict[str, object]:
    fields = (
        "decisions",
        "blockers",
        "changed_files",
        "commands",
        "verification",
    )
    delta: dict[str, object] = {field: [] for field in fields}
    for field in ("goal", "phase", "current_task"):
        delta[field] = {"id": field, "action": "upsert", "value": field}
    delta["next_actions"] = [{"id": name, "action": "upsert", "value": f"Do {name}"}]
    return {
        "schema_version": "project-checkpoint/v1",
        "occurrence_id": name,
        "idempotency_key": f"task:{name}:active",
        "provenance": {
            "agent": "agent-a",
            "session": "session-1",
            "worktree": "/work/wiki",
            "branch": "main",
            "source_event": name,
        },
        "trigger": "task_completed",
        "reason": "durable progress",
        "delta": delta,
        "evidence_event_ids": [name],
    }


@one_process_table
@pytest.mark.parametrize(
    "killpoint",
    [
        "after_preparing",
        "after_prepared",
        "after_applying",
        "after_each_target",
        "before_commit",
        "after_commit",
    ],
)
def test_a_checkpoint_killed_at_any_point_is_finished_by_the_next_one(
    tmp_path: Path, killpoint: str
) -> None:
    """The successor now meets the dead write inside its lease, not after it."""
    _coordinator(tmp_path)
    store = _store(tmp_path)
    child = _child(
        tmp_path,
        _CHECKPOINT,
        json.dumps(_event("first")),
        LLM_WIKI_TRANSACTION_KILLPOINT=killpoint,
    )
    child.communicate(timeout=60)
    assert child.returncode == 86

    began = time.monotonic()
    store.checkpoint("demo", _event("second"), "agent-b", writer_wait_seconds=5)
    took = time.monotonic() - began

    journal = store.read_journal("demo").splitlines()
    assert [
        sum(f"task:{name}:active" in line for line in journal)
        for name in ("first", "second")
    ] == [1, 1]
    assert took < 10
