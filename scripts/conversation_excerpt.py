"""The conversation of a transcript too large for a capture to carry whole.

A capture is bounded, and the bound used to be spent on the raw file: the first and
last 450 KiB of it. Measured on 2026-12-22, 946 of the owner's 1,410 session records
were cut that way, while the conversation inside a transcript over the bound is 27 KB
in the middle case. So the bound is spent on what the record keeps, and head and tail
are taken only from a conversation that does not fit. See
`docs/adr/0025-a-capture-carries-the-conversation.md`.
"""
from __future__ import annotations

import io
import os
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from session_evidence import MAX_EVIDENCE_BYTES, capture_gap_line, conversation_line

# How much of the file a capture reads: 0.3 s on the owner's Mac. A larger file is
# read at both ends, and the nightly completes its record.
MAX_SCAN_BYTES = 64 * 1024 * 1024
# What the record holds, less its header and what redaction may add.
RECORD_CONVERSATION_BYTES = MAX_EVIDENCE_BYTES - 32 * 1024


@dataclass(frozen=True)
class _Said:
    """One line of conversation and the bytes of the file it stands for."""

    start: int
    end: int
    text: str
    size: int


def _said_between(handle: io.BufferedReader, start: int, end: int) -> Iterator[_Said]:
    """The conversation in the whole lines between two offsets."""
    handle.seek(start)
    if start:
        # The line the offset fell inside; its beginning is in the part left out.
        start += len(handle.readline())
    while start < end:
        raw = handle.readline(end - start)
        if not raw:
            return
        text = conversation_line(raw.decode("utf-8", errors="replace"))
        if text is not None:
            yield _Said(start, start + len(raw), text, len(text.encode("utf-8")) + 1)
        start += len(raw)


def _windows(size: int, scan: int) -> list[tuple[int, int]]:
    if size <= scan:
        return [(0, size)]
    return [(0, scan // 2), (size - scan // 2, size)]


def _taken(said: list[_Said], room: int) -> int:
    """How many lines from the start of this list fit in the room."""
    for count, line in enumerate(said):
        room -= line.size
        if room < 0:
            return count
    return len(said)


def _head_and_tail(said: list[_Said], limit: int) -> tuple[list[_Said], list[_Said]]:
    head = said[: _taken(said, limit // 2)]
    rest = said[len(head) :]
    room = limit - sum(line.size for line in head)
    count = _taken(rest[::-1], room)
    return head, rest[len(rest) - count :]


def _split(windows: list[list[_Said]], limit: int) -> tuple[list[_Said], list[_Said]]:
    """What is kept before the gap and after it; nothing after it means no gap."""
    everything = [line for window in windows for line in window]
    if sum(line.size for line in everything) > limit:
        return _head_and_tail(everything, limit)
    return windows[0], [line for window in windows[1:] for line in window]


def _joined(said: list[_Said]) -> str:
    return "".join(f"{line.text}\n" for line in said)


def _excerpt(windows: list[list[_Said]], limit: int, size: int) -> str | None:
    head, tail = _split(windows, limit)
    if not head and not tail:
        return None
    if not tail and len(windows) == 1 and len(head) == len(windows[0]):
        return _joined(head)
    gap_start = head[-1].end if head else 0
    gap_end = tail[0].start if tail else size
    return f"{_joined(head)}{capture_gap_line(gap_end - gap_start)}\n{_joined(tail)}"


def _require_same_file(before: os.stat_result, after: os.stat_result) -> None:
    """A transcript only grows; one replaced or shortened mid-read is not evidence."""
    if (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino) or (
        after.st_size < before.st_size
    ):
        raise ValueError("capture transcript changed while it was read")


def conversation_excerpt(
    path: Path, limit: int, *, scan: int = MAX_SCAN_BYTES
) -> str | None:
    """The conversation of the transcript within `limit`, or None when it holds none."""
    limit = min(limit, RECORD_CONVERSATION_BYTES)
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(path, flags), "rb") as handle:
        before = os.fstat(handle.fileno())
        windows = [
            list(_said_between(handle, start, end))
            for start, end in _windows(before.st_size, scan)
        ]
        _require_same_file(before, os.fstat(handle.fileno()))
    return _excerpt(windows, limit, before.st_size)
