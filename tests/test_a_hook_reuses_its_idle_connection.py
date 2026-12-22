"""One hook reuses an idle runtime connection, and an idle one blocks nobody."""
from __future__ import annotations

import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from reliable_memory import open_operational_db, shared_operational_connections  # noqa: E402


@pytest.fixture
def path(tmp_path: Path) -> Path:
    path = tmp_path / "run" / "one.sqlite3"
    path.parent.mkdir(mode=0o700)
    with closing(open_operational_db(path, busy_ms=50)) as database:
        database.execute("CREATE TABLE note (id INTEGER PRIMARY KEY)")
        database.executemany("INSERT INTO note VALUES (?)", [(n,) for n in range(5000)])
    return path


def _open(path: Path) -> sqlite3.Connection:
    return open_operational_db(path, busy_ms=50)


def _writes_from_outside(path: Path) -> None:
    with closing(sqlite3.connect(path, timeout=0.05)) as other:
        other.execute("INSERT INTO note DEFAULT VALUES")
        other.commit()


def test_a_closed_connection_is_used_again_only_inside_the_scope(path) -> None:
    with shared_operational_connections():
        first = _open(path)
        first.close()
        second = _open(path)
        assert second is first
        nested = _open(path)
        assert nested is not first
        nested.close()
        second.close()
    with pytest.raises(sqlite3.ProgrammingError):
        first.execute("SELECT 1")
    assert _open(path) is not first


@pytest.mark.parametrize("through", ["execute", "cursor"])
def test_a_query_left_half_read_does_not_hold_the_database(path, through) -> None:
    with shared_operational_connections():
        database = _open(path)
        if through == "execute":
            rows = database.execute("SELECT id FROM note")
        else:
            rows = database.cursor()
            rows.execute("SELECT id FROM note")
        assert rows.fetchone()[0] == 0
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            _writes_from_outside(path)
        database.close()
        _writes_from_outside(path)


def test_an_unfinished_transaction_is_rolled_back_not_lent(path) -> None:
    with shared_operational_connections():
        database = _open(path)
        database.execute("BEGIN IMMEDIATE")
        database.execute("DELETE FROM note")
        database.close()
        _writes_from_outside(path)
        with closing(_open(path)) as again:
            assert again is not database
            assert again.execute("SELECT COUNT(*) FROM note").fetchone()[0] == 5001


def test_what_one_user_changed_does_not_reach_the_next(path) -> None:
    with shared_operational_connections():
        database = _open(path)
        database.execute("PRAGMA foreign_keys=OFF")
        database.row_factory = None
        database.isolation_level = "DEFERRED"
        database.set_progress_handler(lambda: 1, 1)
        database.close()
        with closing(_open(path)) as again:
            assert again is database
            row = again.execute("PRAGMA foreign_keys").fetchone()
            assert (row["foreign_keys"], again.isolation_level) == (1, None)


def test_a_replaced_file_gets_a_connection_of_its_own(path, tmp_path) -> None:
    if os.name == "nt":
        pytest.skip("an open file cannot be replaced there")
    with shared_operational_connections():
        first = _open(path)
        first.close()
        path.rename(tmp_path / "old.sqlite3")
        with closing(_open(path)) as fresh:
            assert fresh is not first
            assert fresh.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()[0] == 0
