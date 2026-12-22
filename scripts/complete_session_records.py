"""Give a cut session record the rest of its conversation, from the host's transcript.

A capture runs inside a hook and carries at most one record's worth of conversation.
The nightly has no such bound: this pass finds the records that say they were cut,
reads the transcript whole and writes what is missing (ADR 0025).

- A conversation that fits one record replaces the cut one.
- A longer one is kept in parts, named as the importer names them: `<session>`,
  `<session>-part-02`, and so on. The cut record stays where it is, because the next
  capture of the session writes it again; its first part is `<session>-part-01`.
- A part already kept under any day is not written again.

A transcript the host has deleted leaves its record as it is.

Usage:
  uv run python scripts/complete_session_records.py            # plan only
  uv run python scripts/complete_session_records.py --apply
"""
from __future__ import annotations

import argparse
import re
import sys
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from backfill_sessions import _conversation_file, _transcript_parts  # noqa: E402
from host_transcripts import host_transcript_roots  # noqa: E402
from memory_state import ROOT  # noqa: E402
from session_evidence import (  # noqa: E402
    SESSION_EVIDENCE_DIR,
    evidence_relative_path,
    record_was_cut,
    render_session_document,
    write_session_evidence,
)

# Claude Code deletes a transcript 30 days after its last use; a record older than
# that has nothing to be completed from.
LOOKBACK_DAYS = 31
_PART_NAME = re.compile(r"-part-\d{2,}$")
_HEADER_FIELDS = ("session", "project", "host", "event", "captured_at", "source_event_id")
_SESSION_ID_CHARS = 36


@dataclass
class Outcome:
    """What the pass did, in the terms the nightly log needs."""

    cut: int = 0
    replaced: int = 0
    parts: int = 0
    current: int = 0
    no_transcript: int = 0
    refused: int = 0
    unread: int = 0
    refused_sessions: list[str] = field(default_factory=list)

    def as_line(self, applied: bool) -> str:
        verb = "" if applied else "would have "
        return (
            f"complete_session_records: {self.cut} cut session(s); {verb}completed "
            f"{self.replaced} record(s) and written {self.parts} part(s); "
            f"{self.current} already complete; {self.no_transcript} without a transcript; "
            f"{self.refused} refused; {self.unread} left for the next run"
        )


@dataclass(frozen=True)
class CutRecord:
    """A stored record that says it is not whole, and the header it carries."""

    path: Path
    day: str
    fields: dict[str, str]

    @property
    def session(self) -> str:
        return self.fields["session"]


def _header(document: str) -> dict[str, str]:
    lines = document.split("\n---\n", 1)[0].split("\n")
    pairs = (line.split(": ", 1) for line in lines if ": " in line)
    return {name: value for name, value in pairs if name in _HEADER_FIELDS}


def _cut_record(path: Path) -> CutRecord | None:
    if _PART_NAME.search(path.stem):
        return None
    document = path.read_text(encoding="utf-8", errors="replace")
    fields = _header(document)
    if not record_was_cut(document) or not fields.get("session"):
        return None
    return CutRecord(path, path.parent.name, fields)


def _recent_days(vault: Path, today: str) -> list[Path]:
    oldest = (datetime.fromisoformat(today) - timedelta(days=LOOKBACK_DAYS)).date().isoformat()
    directory = vault / SESSION_EVIDENCE_DIR
    if not directory.is_dir():
        return []
    return sorted(day for day in directory.iterdir() if day.is_dir() and day.name >= oldest)


def cut_records(vault: Path, today: str) -> list[CutRecord]:
    """The newest cut record of each session; an older day's is the same start."""
    newest: dict[str, CutRecord] = {}
    for day in _recent_days(vault, today):
        for path in sorted(day.glob("*.md")):
            record = _cut_record(path)
            if record is not None:
                newest[record.session] = record
    return list(newest.values())


def _transcript_names(root: Path, path: Path) -> Iterator[str]:
    """The names a session id can have in a path, the surest first.

    Claude Code names the file by it, Codex ends the file's name with it, and
    Antigravity names a directory above the file.
    """
    yield path.stem
    yield path.stem[-_SESSION_ID_CHARS:]
    yield from path.relative_to(root).parts[:-1]


def transcripts_by_session(roots: tuple[Path, ...], wanted: set[str]) -> dict[str, Path]:
    found: dict[str, tuple[int, Path]] = {}
    for root in roots:
        for path in sorted(root.rglob("*.jsonl")) if root.is_dir() else []:
            for rank, name in enumerate(_transcript_names(root, path)):
                if name in wanted and rank < found.get(name, (rank + 1, path))[0]:
                    found[name] = (rank, path)
    return {name: path for name, (_rank, path) in found.items() if _conversation_file(path)}


def _body(document: str) -> str:
    """The conversation in a stored record, without its header and its title."""
    return document.split("\n# Session ", 1)[-1].split("\n", 1)[-1]


def _kept_bodies(vault: Path, names: tuple[str, ...]) -> set[str]:
    directory = vault / SESSION_EVIDENCE_DIR
    kept = [path for name in names for path in directory.glob(f"*/{name}.md")]
    return {_body(path.read_text(encoding="utf-8", errors="replace")) for path in kept}


def _part_names(session: str, index: int) -> tuple[str, ...]:
    """The importer keeps the first part under the session's own name."""
    name = f"{session}-part-{index + 1:02d}"
    return (name, session) if index == 0 else (name,)


def _missing_parts(vault: Path, record: CutRecord, parts: list[str]) -> dict[str, str]:
    """{record name: transcript text} for every part no day holds yet."""
    missing: dict[str, str] = {}
    for index, text in enumerate(parts):
        names = _part_names(record.session, index)
        paths = tuple(
            Path(evidence_relative_path(record.day, name)).stem for name in names
        )
        if _body(render_session_document(record.fields, text)) not in _kept_bodies(vault, paths):
            missing[names[0]] = text
    return missing


def _write(vault: Path, record: CutRecord, name: str, text: str, outcome: Outcome) -> bool:
    fields = {**record.fields, "session": name, "captured_at": _captured_at(record)}
    if write_session_evidence(vault, fields, text) is not None:
        return True
    outcome.refused += 1
    outcome.refused_sessions.append(name)
    return False


def _captured_at(record: CutRecord) -> str:
    """The record's own time; the directory it is in decides its day."""
    captured = record.fields.get("captured_at", "")
    return captured if captured.startswith(record.day) else f"{record.day}T00:00:00"


def _complete(
    vault: Path, record: CutRecord, parts: list[str], outcome: Outcome, *, apply: bool
) -> None:
    if len(parts) == 1:
        if not apply or _write(vault, record, record.session, parts[0], outcome):
            outcome.replaced += 1
        return
    missing = _missing_parts(vault, record, parts)
    if not missing:
        outcome.current += 1
    for name, text in missing.items():
        if not apply or _write(vault, record, name, text, outcome):
            outcome.parts += 1


def _parts_of(path: Path | None) -> list[str]:
    if path is None:
        return []
    try:
        return _transcript_parts(path)
    except OSError:
        return []


def complete(
    vault: Path,
    roots: tuple[Path, ...],
    *,
    apply: bool,
    today: str | None = None,
    budget_seconds: float = float("inf"),
) -> Outcome:
    """Complete every cut record of the last month whose transcript still exists."""
    stop = time.monotonic() + budget_seconds
    records = cut_records(vault, today or datetime.now().date().isoformat())
    transcripts = transcripts_by_session(roots, {record.session for record in records})
    outcome = Outcome(cut=len(records))
    # The newest first: tonight's consolidation reads today's records.
    for index, record in enumerate(sorted(records, key=lambda item: item.day, reverse=True)):
        if time.monotonic() >= stop:
            outcome.unread = len(records) - index
            break
        parts = _parts_of(transcripts.get(record.session))
        if not parts:
            outcome.no_transcript += 1
            continue
        _complete(vault, record, parts, outcome, apply=apply)
    return outcome


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--apply", action="store_true", help="Write (default: plan only)")
    parser.add_argument("--budget-seconds", type=float, default=float("inf"))
    args = parser.parse_args()
    outcome = complete(
        ROOT, host_transcript_roots(), apply=args.apply, budget_seconds=args.budget_seconds
    )
    print(outcome.as_line(args.apply))
    for session in outcome.refused_sessions:
        print(f"  refused: {session}", file=sys.stderr)
    return 1 if outcome.refused else 0


if __name__ == "__main__":
    raise SystemExit(main())
