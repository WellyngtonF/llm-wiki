"""What the consolidation still has to read of a day, in prompts of a bounded size.

A prompt used to share its size between twelve records, so each one gave about
16 000 characters: its head and its tail. The plan reads every record whole
(ADR 0026). A record larger than one prompt is read in several, and small ones
share a prompt.

What was read is remembered as a position in each record. A session that goes on
gives the same record, only longer — later the same day, or under the next day —
and only the new end of it is read.

A very long session has a cut record beside its parts. The parts hold all of it, so
the cut record is not read. A long block the day already said word for word is sent
once.
"""
from __future__ import annotations

import hashlib
import sys
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from reliable_memory import sha256_bytes  # noqa: E402
from session_evidence import (  # noqa: E402
    SESSION_EVIDENCE_DIR,
    record_was_cut,
    split_record,
)

# Session records, or pieces of long ones, that one consolidation call reads.
MAX_RECORDS = 12
MAX_PROMPT_CHARS = 200_000
# A shorter block can be the same words with another meaning: "yes, do it".
MIN_REPEAT_CHARS = 200
CONTINUED_NOTE = "_(the beginning of this session was read before; this is what follows)_\n\n"
_DIGEST_CHARS = 16


@dataclass(frozen=True)
class Record:
    """A stored record as it was when the plan was made."""

    path: Path
    head: str
    body: str
    size: int

    @property
    def name(self) -> str:
        return self.path.stem


@dataclass(frozen=True)
class Piece:
    """A stretch of one record's conversation that fits in one prompt."""

    path: Path
    head: str
    start: int
    end: int
    text: str

    def rendered(self) -> str:
        note = CONTINUED_NOTE if self.start else ""
        return f"=== session {self.path.stem} ===\n{self.head}{note}{self.text}"

    def identity(self) -> str:
        return f"{self.path.name}:{self.start}:{self.end}:{sha256_bytes(self.text.encode('utf-8'))}"


def read_record(path: Path) -> Record | None:
    try:
        data = path.read_bytes()
    except OSError:
        return None
    head, body = split_record(data.decode("utf-8", errors="ignore"))
    return Record(path, head, body, len(data))


def _digest(text: str) -> str:
    return sha256_bytes(text.encode("utf-8"))[:_DIGEST_CHARS]


def _kept_in_parts(vault: Path, record: Record) -> bool:
    if not record_was_cut(record.body):
        return False
    parts = (Path(vault) / SESSION_EVIDENCE_DIR).glob(f"*/{record.name}-part-*.md")
    return any(True for _ in parts)


class ReadMarks:
    """How far each record was read, from every day's stored marks."""

    def __init__(self, vault: Path, days: Iterable[tuple[str, Mapping[str, object]]]) -> None:
        self._vault = Path(vault)
        self._marks: dict[str, list[tuple[str, dict]]] = {}
        for day, marks in days:
            for name, mark in marks.items():
                if isinstance(mark, dict) and isinstance(mark.get("chars"), int):
                    self._marks.setdefault(name, []).append((day, mark))

    def position(self, record: Record) -> int:
        """The length of the beginning of this record that was already read."""
        marks = self._marks.get(record.name, ())
        return max((self._read(record, day, mark) for day, mark in marks), default=0)

    def _read(self, record: Record, day: str, mark: dict) -> int:
        """Nothing, when the marked text is not how this record begins."""
        read = self._text_read(record, day, mark["chars"])
        if read is None or _digest(read) != mark.get("sha"):
            return 0
        return min(len(read), len(record.body)) if _one_begins_the_other(read, record.body) else 0

    def _text_read(self, record: Record, day: str, chars: int) -> str | None:
        """The marked text, from this record or from the longer one a later day holds."""
        if chars <= len(record.body):
            return record.body[:chars]
        marked = read_record(self._vault / SESSION_EVIDENCE_DIR / day / record.path.name)
        return None if marked is None else marked.body[:chars]


def _one_begins_the_other(one: str, other: str) -> bool:
    return one.startswith(other) or other.startswith(one)


def _blocks(body: str) -> Iterator[tuple[int, int]]:
    """Where each block of text begins and ends, its blank line included."""
    begin = 0
    while begin < len(body):
        blank = body.find("\n\n", begin)
        end = len(body) if blank < 0 else blank + 2
        # A block longer than a prompt is cut: there is no better place.
        end = min(end, begin + MAX_PROMPT_CHARS)
        yield begin, end
        begin = end


def _is_repeat(block: str, seen: set[bytes]) -> bool:
    """Whether the day already said this long block, word for word.

    An agent woken every few minutes gets the same instructions every time. The
    whole day is looked at, read or not, so a plan made again cuts the same pieces.
    """
    if len(block) < MIN_REPEAT_CHARS:
        return False
    digest = hashlib.sha256(block.strip().encode("utf-8")).digest()
    known = digest in seen
    seen.add(digest)
    return known


def _unread(record: Record, position: int, seen: set[bytes]) -> Iterator[tuple[int, str]]:
    """(where it begins, text) of every block after the position; a repeat has no text."""
    for begin, end in _blocks(record.body):
        repeat = _is_repeat(record.body[begin:end], seen)
        if end > position:
            begin = max(begin, position)
            yield begin, "" if repeat else record.body[begin:end]


def _pieces(record: Record, position: int, seen: set[bytes]) -> Iterator[Piece]:
    start, text = position, ""
    for begin, block in _unread(record, position, seen):
        if len(text) + len(block) > MAX_PROMPT_CHARS:
            yield Piece(record.path, record.head, start, begin, text)
            start, text = begin, ""
        text += block
    if text.strip():
        yield Piece(record.path, record.head, start, len(record.body), text)


def _fits(batch: list[Piece], piece: Piece) -> bool:
    size = sum(len(item.text) for item in batch) + len(piece.text)
    return len(batch) < MAX_RECORDS and size <= MAX_PROMPT_CHARS


def _batches(pieces: Iterable[Piece]) -> list[list[Piece]]:
    batches: list[list[Piece]] = []
    for piece in pieces:
        if batches and _fits(batches[-1], piece):
            batches[-1].append(piece)
        else:
            batches.append([piece])
    return batches


@dataclass(frozen=True)
class Plan:
    """One day's unread text in batches, and the marks to store as they are read."""

    records: tuple[Record, ...]
    positions: Mapping[str, int]
    batches: list[list[Piece]]

    def marks(self, finished: Iterable[bool]) -> dict[str, dict[str, object]]:
        """The marks after the batches finished so far, up to the first that is not.

        A batch after an unfinished one is left out: the next run must meet the same
        text from the unfinished batch on, or it would pack it differently and ask
        again for what was answered.
        """
        reached = dict(self.positions)
        for batch, done in zip(self.batches, finished):
            if not done:
                break
            reached.update({piece.path.stem: piece.end for piece in batch})
        return {record.name: _mark(record, reached[record.name]) for record in self.records}


def _mark(record: Record, chars: int) -> dict[str, object]:
    return {"chars": chars, "sha": _digest(record.body[:chars]), "bytes": record.size}


def plan_day(vault: Path, paths: Iterable[Path], read: ReadMarks) -> Plan:
    records = tuple(record for record in map(read_record, paths) if record is not None)
    positions = {
        record.name: len(record.body) if _kept_in_parts(vault, record) else read.position(record)
        for record in records
    }
    seen: set[bytes] = set()
    unread = [_pieces(record, positions[record.name], seen) for record in records]
    pieces = [piece for record_pieces in unread for piece in record_pieces]
    return Plan(records, positions, _batches(pieces))


def unchanged(paths: Iterable[Path], marks: object) -> bool:
    """Whether every record still has the size it had when it was read.

    A day closed before the marks existed has none, and is not reopened by them.
    """
    if not isinstance(marks, dict) or not marks:
        return True
    return all(_same_size(path, marks.get(path.stem)) for path in paths)


def _same_size(path: Path, mark: object) -> bool:
    if not isinstance(mark, dict):
        return True
    return path.stat().st_size == mark.get("bytes")
