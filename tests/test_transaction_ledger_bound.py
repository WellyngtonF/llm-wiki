"""The transaction ledger is permanent, so what each row costs is bounded instead.

On 2026-12-16 `run/markdown-transactions-v3.sqlite3` crossed the 256 MiB bound
every runtime database was read under; every Markdown writer was refused and the
nightly stopped for five days. 180 MiB of it was one hash per live page in each
compile transaction. See `docs/adr/0014-the-transaction-ledger-is-permanent.md`.
"""
from __future__ import annotations

from pathlib import Path

import doctor
import installed_memory_repair
import pytest
import reliable_memory
from knowledge_tree import (
    knowledge_tree_precondition,
    snapshot_knowledge_tree,
    validate_knowledge_tree,
)
from markdown_transaction import MarkdownChange, MarkdownCoordinator, TransactionFailure
from reliable_memory import canonical_json_bytes


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    root = tmp_path / "vault"
    (root / "knowledge/notes/archive").mkdir(parents=True)
    (root / "knowledge/index.md").write_bytes(b"index-v1\n")
    for name in ("alpha", "beta", "gamma"):
        (root / f"knowledge/notes/{name}.md").write_bytes(f"# {name}\n".encode())
    (root / "knowledge/notes/archive/old.md").write_bytes(b"# old\n")
    return root


@pytest.fixture
def state_root(tmp_path: Path) -> Path:
    return tmp_path / "state"


def _prepared(coordinator: MarkdownCoordinator, vault: Path, change: MarkdownChange):
    return coordinator.prepare(
        [change],
        operation_id=f"ledger:{change.path}",
        preconditions={
            "knowledge_tree": knowledge_tree_precondition(snapshot_knowledge_tree(vault))
        },
    )


def test_the_tree_is_the_live_pages_outside_an_archive(vault: Path):
    assert sorted(snapshot_knowledge_tree(vault)) == [
        "knowledge/notes/alpha.md",
        "knowledge/notes/beta.md",
        "knowledge/notes/gamma.md",
    ]


def test_a_tree_of_770_pages_costs_kilobytes_not_a_hundred(vault: Path):
    pages = {
        f"knowledge/notes/a-fairly-ordinary-note-slug-{number:04d}.md": "a" * 64
        for number in range(770)
    }

    precondition = knowledge_tree_precondition(pages)

    assert len(canonical_json_bytes(precondition)) < 5 * 1024
    assert len(canonical_json_bytes(pages)) > 60 * 1024
    assert validate_knowledge_tree(precondition) == precondition


@pytest.mark.parametrize(
    "broken",
    [
        {"pages": 4},
        {"members": "not base64!"},
        {"sha256": "0" * 63},
        {"schema_version": "knowledge-tree/v0"},
        {"extra": 1},
    ],
)
def test_a_malformed_tree_precondition_is_refused(broken: dict):
    precondition = knowledge_tree_precondition({"knowledge/notes/a.md": "b" * 64})
    with pytest.raises(ValueError, match="knowledge tree"):
        validate_knowledge_tree({**precondition, **broken})


def test_an_unchanged_tree_commits(vault: Path, state_root: Path):
    coordinator = MarkdownCoordinator(vault, state_root)
    transaction = _prepared(
        coordinator, vault, MarkdownChange.replace("knowledge/index.md", b"index-v2\n")
    )

    assert coordinator.apply(transaction.id).state == "committed"
    assert (vault / "knowledge/index.md").read_bytes() == b"index-v2\n"


def test_a_page_added_since_is_no_concern_of_the_tree(vault: Path, state_root: Path):
    """The per-page hashes it replaces never named a page created later either."""
    coordinator = MarkdownCoordinator(vault, state_root)
    transaction = _prepared(
        coordinator, vault, MarkdownChange.replace("knowledge/index.md", b"index-v2\n")
    )
    (vault / "knowledge/notes/delta.md").write_bytes(b"# delta\n")

    assert coordinator.apply(transaction.id).state == "committed"


@pytest.mark.parametrize("move", ["edit", "delete"])
def test_a_page_read_that_changed_since_refuses_the_write(
    vault: Path, state_root: Path, move: str
):
    coordinator = MarkdownCoordinator(vault, state_root)
    transaction = _prepared(
        coordinator, vault, MarkdownChange.replace("knowledge/index.md", b"index-v2\n")
    )
    page = vault / "knowledge/notes/beta.md"
    if move == "edit":
        page.write_bytes(b"# beta, edited elsewhere\n")
    else:
        page.unlink()

    with pytest.raises(TransactionFailure, match="knowledge tree precondition"):
        coordinator.apply(transaction.id)
    assert (vault / "knowledge/index.md").read_bytes() == b"index-v1\n"


def test_a_resumed_apply_counts_its_own_written_page_as_before(
    vault: Path, state_root: Path, monkeypatch: pytest.MonkeyPatch
):
    """Recovery re-checks the tree after the page was written but not marked."""
    coordinator = MarkdownCoordinator(vault, state_root)
    transaction = _prepared(
        coordinator, vault, MarkdownChange.replace("knowledge/notes/alpha.md", b"# A2\n")
    )
    mark_applied = coordinator._mark_operation_applied
    failed = False

    def fail_once(transaction_id, position):
        nonlocal failed
        if not failed:
            failed = True
            raise RuntimeError("injected after the page was written")
        mark_applied(transaction_id, position)

    monkeypatch.setattr(coordinator, "_mark_operation_applied", fail_once)
    with pytest.raises(RuntimeError, match="injected"):
        coordinator.apply(transaction.id)
    assert (vault / "knowledge/notes/alpha.md").read_bytes() == b"# A2\n"

    monkeypatch.setattr(coordinator, "_mark_operation_applied", mark_applied)
    assert coordinator.apply(transaction.id).state == "committed"


def test_the_ledger_has_its_own_bound(tmp_path: Path):
    assert installed_memory_repair.active_database_max_bytes("coordinator") == (
        4 * 1024**3
    )
    assert installed_memory_repair.active_database_max_bytes("queue") == 256 * 1024**2


def test_an_oversized_runtime_file_names_itself_and_its_size(tmp_path: Path):
    """"must be a bounded regular file" read as a permission problem for five days."""
    run = tmp_path / "run"
    run.mkdir()
    database = run / "markdown-transactions-v3.sqlite3"
    database.write_bytes(b"x" * 2048)

    with pytest.raises(PermissionError) as raised:
        reliable_memory.validate_operational_db_file(database, tmp_path, max_bytes=1024)

    assert str(raised.value) == (
        "runtime file markdown-transactions-v3.sqlite3 is 2048 bytes, "
        "over its 1024-byte bound"
    )


def test_doctor_names_a_ledger_past_its_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    run = tmp_path / "run"
    run.mkdir()
    database = run / "markdown-transactions-v3.sqlite3"
    database.write_bytes(b"x" * 2048)
    monkeypatch.setattr(doctor, "MAX_COORDINATOR_DB_BYTES", 1024)
    details, _states = doctor._empty_transaction_details()

    result = doctor._unusable_transaction_database(
        "regular", database, tmp_path, details, float("inf")
    )

    assert result["status"] == "error"
    assert "2048 bytes, over its 1024-byte bound" in result["message"]


@pytest.mark.parametrize(
    ("size", "status"), [(749, "ok"), (750, "degraded"), (1000, "degraded")]
)
def test_doctor_warns_at_three_quarters_of_the_bound(
    monkeypatch: pytest.MonkeyPatch, size: int, status: str
):
    monkeypatch.setattr(doctor, "MAX_COORDINATOR_DB_BYTES", 1000)
    monkeypatch.setattr(doctor, "COORDINATOR_DB_WARNING_BYTES", 750)
    healthy = doctor._result(
        "transactions", "ok", "Transaction state is healthy.", {"database_bytes": size}
    )

    assert doctor._ledger_size_verdict(healthy)["status"] == status

