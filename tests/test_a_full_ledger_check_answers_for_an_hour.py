"""One full read of a runtime database answers for an hour of ordinary writers."""
from __future__ import annotations

import json
import shutil
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import integration_adapter  # noqa: E402
import markdown_transaction  # noqa: E402
import reliable_memory  # noqa: E402

from tests.adopted_capture_vault import adopted_capture_vault  # noqa: E402


@pytest.fixture
def ledger(tmp_path: Path) -> Path:
    path = tmp_path / "run" / "ledger.sqlite3"
    path.parent.mkdir()
    with closing(sqlite3.connect(path)) as database, database:
        database.execute("CREATE TABLE parent(id INTEGER PRIMARY KEY)")
        database.execute("CREATE TABLE child(parent REFERENCES parent(id))")
        database.executemany("INSERT INTO parent VALUES (?)", [(n,) for n in range(2000)])
    return path


@pytest.fixture
def full_reads(monkeypatch) -> list[int]:
    reads: list[int] = []
    checks = reliable_memory._every_page_and_reference_checks
    monkeypatch.setattr(
        reliable_memory,
        "_every_page_and_reference_checks",
        lambda database: reads.append(1) or checks(database),
    )
    return reads


def _sound_in_a_new_process(path: Path) -> bool:
    reliable_memory._SOUND_DATABASES.clear()
    with closing(sqlite3.connect(path)) as database:
        return reliable_memory.database_structure_sound(database)


def _write(path: Path, statement: str) -> None:
    with closing(sqlite3.connect(path)) as database, database:
        database.execute(statement)


def _receipt(path: Path) -> Path:
    return reliable_memory._check_receipt_path(str(path), "structure")


def test_writers_accept_the_check_another_process_made(ledger, full_reads) -> None:
    with reliable_memory.recent_check_is_enough():
        assert _sound_in_a_new_process(ledger)
        _write(ledger, "INSERT INTO parent DEFAULT VALUES")
        assert _sound_in_a_new_process(ledger)

    assert len(full_reads) == 1


def test_an_inspection_reads_everything_and_leaves_no_receipt(ledger, full_reads) -> None:
    assert _sound_in_a_new_process(ledger)
    assert not _receipt(ledger).exists()

    with reliable_memory.recent_check_is_enough():
        assert _sound_in_a_new_process(ledger)
    _write(ledger, "INSERT INTO child VALUES (404404)")

    assert not _sound_in_a_new_process(ledger)
    assert len(full_reads) == 3


@pytest.mark.parametrize("age", [reliable_memory.RECENT_CHECK_SECONDS, -60])
def test_an_old_or_future_receipt_answers_nothing(ledger, full_reads, age) -> None:
    with reliable_memory.recent_check_is_enough():
        assert _sound_in_a_new_process(ledger)
        receipt = json.loads(_receipt(ledger).read_text())
        receipt["checked_at"] -= age
        _receipt(ledger).write_text(json.dumps(receipt))
        assert _sound_in_a_new_process(ledger)

    assert len(full_reads) == 2


def test_a_replaced_or_shorter_file_is_read_again(ledger, full_reads) -> None:
    with reliable_memory.recent_check_is_enough():
        assert _sound_in_a_new_process(ledger)
        shutil.copy(ledger, ledger.with_suffix(".copy"))
        ledger.with_suffix(".copy").replace(ledger)
        assert _sound_in_a_new_process(ledger)
        _write(ledger, "DELETE FROM parent")
        with closing(sqlite3.connect(ledger)) as database:
            database.execute("VACUUM")
        assert _sound_in_a_new_process(ledger)

    assert len(full_reads) == 3


@pytest.mark.parametrize("content", ["", "[]", "{}", '{"checked_at": "now"}'])
def test_an_unreadable_receipt_answers_nothing(ledger, full_reads, content) -> None:
    with reliable_memory.recent_check_is_enough():
        assert _sound_in_a_new_process(ledger)
        _receipt(ledger).write_text(content)
        assert _sound_in_a_new_process(ledger)

    assert len(full_reads) == 2


def test_a_fault_is_never_remembered(ledger, full_reads) -> None:
    _write(ledger, "INSERT INTO child VALUES (404404)")

    with reliable_memory.recent_check_is_enough():
        assert not _sound_in_a_new_process(ledger)
        assert not _receipt(ledger).exists()
        assert not _sound_in_a_new_process(ledger)

    assert len(full_reads) == 2


def test_only_an_entry_point_that_asks_accepts_or_leaves_a_receipt(
    tmp_path, monkeypatch, full_reads
) -> None:
    state_root, _project = adopted_capture_vault(tmp_path, monkeypatch, integration_adapter)
    vault = tmp_path / "vault"
    # A file written less than 20 ms ago is read again within one process. On a fast
    # machine that was true of the first opening here and not of the last.
    monkeypatch.setattr(reliable_memory, "_SETTLED_FILE_NS", 0)

    def opened_in_a_new_process() -> int:
        reliable_memory._SOUND_DATABASES.clear()
        markdown_transaction._ADOPTION_VALIDATION_CACHE.clear()
        before = len(full_reads)
        markdown_transaction.active_markdown_coordinator(vault, state_root)
        return len(full_reads) - before

    monkeypatch.setattr(
        integration_adapter,
        "_run_active_capture_worker_once",
        opened_in_a_new_process,
    )
    whole = opened_in_a_new_process()
    assert whole > 0
    assert not list((state_root / "cache").glob("checked-*"))

    assert integration_adapter.main(["--capture-worker"]) > 0
    assert list((state_root / "cache").glob("checked-*"))
    assert integration_adapter.main(["--capture-worker"]) == 0
    assert opened_in_a_new_process() == whole
