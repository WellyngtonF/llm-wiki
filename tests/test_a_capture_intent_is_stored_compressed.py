"""A capture intent is gzip on disk, and what older releases wrote still reads (ADR 0019)."""
from __future__ import annotations

import gzip
import json
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import capture_intent_file  # noqa: E402
import flush_memory  # noqa: E402
import integration_adapter  # noqa: E402
from memory_state import MAX_CAPTURE_INTENT_BYTES  # noqa: E402
from reliable_memory import sha256_bytes  # noqa: E402

from tests.adopted_capture_vault import (  # noqa: E402
    adopted_capture_vault,
    capture_task_count,
    host_transcript,
    published_intents,
)

SESSION_END = {
    "session_id": "compressed-session",
    "hook_event_name": "SessionEnd",
    "timestamp": "2026-12-22T10:00:00Z",
}


def _publish(state_root: Path, project: Path) -> str | None:
    lines = [
        json.dumps({"type": "user", "message": {"role": "user", "content": f"line {n} " * 40}})
        for n in range(200)
    ]
    transcript = host_transcript(state_root, "session.jsonl", "\n".join(lines))
    return integration_adapter._publish_intent_from_payload(
        "claude",
        "session_end",
        {**SESSION_END, "cwd": str(project), "transcript_path": str(transcript)},
    )


def _indexed(state_root: Path) -> list[tuple]:
    with sqlite3.connect(state_root / "run/queue-v3.sqlite3") as database:
        return database.execute("SELECT intent_sha256,byte_size FROM capture_intents").fetchall()


def test_the_file_is_small_and_the_queue_names_its_bytes(tmp_path, monkeypatch) -> None:
    state_root, project = adopted_capture_vault(tmp_path, monkeypatch, integration_adapter)
    assert _publish(state_root, project)

    (path,) = published_intents(state_root)
    data = path.read_bytes()
    encoded = gzip.decompress(data)
    assert len(data) * 2 < len(encoded)
    assert _indexed(state_root) == [(sha256_bytes(data), len(data))]
    assert flush_memory._decode_capture_intent(data) == json.loads(encoded)


@pytest.mark.parametrize("rewrite", [gzip.decompress, lambda data: gzip.compress(
    gzip.decompress(data), 9, mtime=0)], ids=["plain", "another-zlib"])
def test_a_record_published_again_keeps_the_bytes_already_there(
    tmp_path, monkeypatch, rewrite
) -> None:
    state_root, project = adopted_capture_vault(tmp_path, monkeypatch, integration_adapter)
    current = capture_intent_file.stored
    monkeypatch.setattr(capture_intent_file, "stored", lambda encoded: rewrite(current(encoded)))
    first = _publish(state_root, project)
    (path,) = published_intents(state_root)
    before = path.read_bytes()
    monkeypatch.setattr(capture_intent_file, "stored", current)

    assert _publish(state_root, project) == first
    assert path.read_bytes() == before
    assert capture_task_count(state_root) == 1


def test_a_plain_file_from_an_older_release_reads() -> None:
    assert capture_intent_file.readable(b'{"schema_version":"x"}') == b'{"schema_version":"x"}'


def test_the_same_record_is_always_the_same_bytes() -> None:
    assert capture_intent_file.stored(b"{}") == capture_intent_file.stored(b"{}")


@pytest.mark.parametrize(
    "data",
    [
        capture_intent_file.stored(b"{}")[:-4],
        capture_intent_file.stored(b"{}") + b"more",
        capture_intent_file.stored(b" " * (MAX_CAPTURE_INTENT_BYTES + 1)),
        capture_intent_file.GZIP_MAGIC + b"not gzip at all",
    ],
    ids=["cut", "followed", "too-big", "broken"],
)
def test_a_file_that_is_not_one_whole_bounded_intent_is_refused(data) -> None:
    with pytest.raises(ValueError):
        capture_intent_file.readable(data)
    with pytest.raises(RuntimeError):
        flush_memory._decode_capture_intent(data)
