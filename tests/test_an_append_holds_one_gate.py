"""An append reads, prepares and applies under one writer gate.

Each step used to take the gate for itself, so another hook could write between
the read and the apply. The append then lost its compare-and-swap, was
quarantined, and started over with what was left of its deadline; on 2026-12-22
seven breadcrumbs of the live vault ended there. See
`docs/research/2026-12-22-an-append-holds-one-gate.md`.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path

import markdown_transaction
import pytest
from markdown_transaction import MarkdownCoordinator, WriterGateTimeout

from tests.slow_machine import LONG_TIMEOUT

_WORKERS = 4
_ROUNDS = 5


@pytest.fixture
def vault(tmp_path: Path, monkeypatch) -> Path:
    root = tmp_path / "vault"
    (root / "knowledge" / "daily").mkdir(parents=True)
    monkeypatch.setenv("LLM_WIKI_ROOT", str(root))
    monkeypatch.setenv("LLM_WIKI_STATE_ROOT", str(tmp_path / "state"))
    return root


@pytest.fixture
def daily(vault: Path) -> Path:
    path = vault / "knowledge" / "daily" / "2026-12-22.md"
    path.write_bytes(b"# 2026-12-22\n")
    return path


def _states(vault: Path) -> list[str]:
    coordinator = MarkdownCoordinator(vault, vault.parent / "state")
    with sqlite3.connect(coordinator.database_path) as database:
        return [row[0] for row in database.execute('SELECT state FROM "transaction"')]


def test_no_other_writer_gets_in_between_the_read_and_the_apply(
    vault: Path, daily: Path, monkeypatch
):
    original = MarkdownCoordinator.prepare
    refused: list[bool] = []

    def try_to_write() -> None:
        other = MarkdownCoordinator(vault, vault.parent / "state")
        try:
            with other.writer_gate(wait_seconds=0.05):
                refused.append(False)
        except WriterGateTimeout:
            refused.append(True)

    def prepare(self, changes, **kwargs):
        rival = threading.Thread(target=try_to_write)
        rival.start()
        rival.join(LONG_TIMEOUT)
        return original(self, changes, **kwargs)

    monkeypatch.setattr(MarkdownCoordinator, "prepare", prepare)
    markdown_transaction.append_knowledge("append:one", daily, b"one\n")

    assert refused == [True]
    assert daily.read_bytes() == b"# 2026-12-22\none\n"


def test_concurrent_appends_never_refuse_one_another(vault: Path, daily: Path):
    start = threading.Barrier(_WORKERS)
    failures: list[BaseException] = []

    def work(worker: int) -> None:
        try:
            start.wait(LONG_TIMEOUT)
            for turn in range(_ROUNDS):
                markdown_transaction.append_knowledge(
                    f"append:{worker}:{turn}", daily, f"{worker}:{turn}\n".encode()
                )
        except BaseException as error:  # noqa: BLE001 - reported by the assertion
            failures.append(error)

    workers = [threading.Thread(target=work, args=(n,)) for n in range(_WORKERS)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(LONG_TIMEOUT)

    assert failures == []
    lines = daily.read_text().splitlines()[1:]
    assert sorted(lines) == sorted(
        f"{worker}:{turn}" for worker in range(_WORKERS) for turn in range(_ROUNDS)
    )
    assert _states(vault) == ["committed"] * (_WORKERS * _ROUNDS)


@pytest.mark.parametrize("reader", ["_bounded_digest", "_descriptor_bytes"])
def test_an_editor_saving_under_the_read_costs_a_retry_not_the_record(
    vault: Path, daily: Path, monkeypatch, reader: str
):
    """An editor takes no gate, so its save can still land inside a read."""
    original = getattr(markdown_transaction, reader)
    saved: list[bool] = []

    def read_while_saving(descriptor, *arguments):
        content = original(descriptor, *arguments)
        if not saved:
            saved.append(True)
            with open(daily, "ab") as handle:
                handle.write(b"typed by hand\n")
        return content

    monkeypatch.setattr(markdown_transaction, reader, read_while_saving)
    markdown_transaction.append_knowledge(
        "append:one", daily, b"one\n", deadline=time.monotonic() + LONG_TIMEOUT
    )

    assert saved == [True]
    assert daily.read_bytes() == b"# 2026-12-22\ntyped by hand\none\n"


def test_an_append_behind_a_busy_gate_still_ends_at_its_deadline(
    vault: Path, daily: Path
):
    holding, done = threading.Event(), threading.Event()

    def hold() -> None:
        other = MarkdownCoordinator(vault, vault.parent / "state")
        with other.writer_gate():
            holding.set()
            done.wait(LONG_TIMEOUT)

    holder = threading.Thread(target=hold)
    holder.start()
    assert holding.wait(LONG_TIMEOUT)
    started = time.monotonic()
    try:
        with pytest.raises(WriterGateTimeout):
            markdown_transaction.append_knowledge(
                "append:late", daily, b"late\n", deadline=started + 0.3
            )
    finally:
        done.set()
        holder.join(LONG_TIMEOUT)

    assert time.monotonic() - started < markdown_transaction._WRITER_WAIT_SECONDS
    assert daily.read_bytes() == b"# 2026-12-22\n"
