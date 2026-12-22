"""A long session keeps its middle: in the capture when it fits, after the nightly when not.

See `docs/adr/0025-a-capture-carries-the-conversation.md`.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

DAY = "2026-12-22"


def _said(text: str, role: str = "assistant") -> str:
    entry = {"type": role, "message": {"content": [{"type": "text", "text": text}]}}
    return json.dumps(entry) + "\n"


def _tool_output(size: int) -> str:
    block = {"type": "tool_result", "content": "x" * size}
    return json.dumps({"type": "user", "message": {"content": [block]}}) + "\n"


def _transcript(path: Path, *lines: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(lines), encoding="utf-8", newline="\n")
    return path


def _rendered_capture(path: Path) -> str:
    from integration_adapter import _capture_transcript_text
    from session_evidence import render_transcript

    return render_transcript(_capture_transcript_text(path))


def test_tool_output_does_not_push_the_middle_out(tmp_path):
    output = _tool_output(700 * 1024)
    path = _transcript(
        tmp_path / "s.jsonl", _said("start"), output, _said("middle"), output, _said("end")
    )

    assert _rendered_capture(path) == (
        "**assistant:** start\n\n**assistant:** middle\n\n**assistant:** end"
    )


@pytest.mark.parametrize(
    "line",
    [
        _said("a question\nwith two lines", "user"),
        json.dumps(
            {
                "type": "assistant",
                "message": {
                    "content": [
                        {"type": "text", "text": "I will look"},
                        {"type": "tool_use", "name": "Bash", "input": {"command": "ls  -la"}},
                    ]
                },
            }
        ),
        json.dumps(
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "from Codex"}],
                },
            }
        ),
        json.dumps({"step_index": 1, "type": "USER_INPUT", "content": "from Antigravity"}),
    ],
)
def test_a_carried_line_renders_as_the_line_it_stands_for(line):
    from session_evidence import conversation_line, render_transcript

    carried = conversation_line(line)

    assert render_transcript(line) != ""
    assert render_transcript(str(carried)) == render_transcript(line)


def test_a_line_that_says_nothing_is_not_carried():
    from session_evidence import conversation_line

    assert [conversation_line(_tool_output(10)), conversation_line("not json")] == [None, None]


def test_a_conversation_over_the_bound_keeps_both_ends_and_says_so(tmp_path):
    from session_evidence import MAX_EVIDENCE_BYTES, record_was_cut

    turns = [_said(f"turn {index} " + "w" * 1000) for index in range(1500)]
    rendered = _rendered_capture(_transcript(tmp_path / "s.jsonl", *turns))

    assert "**assistant:** turn 0 " in rendered
    assert "**assistant:** turn 1499 " in rendered
    assert "turn 750 " not in rendered
    assert record_was_cut(rendered)
    assert len(rendered.encode("utf-8")) < MAX_EVIDENCE_BYTES


def test_a_file_over_the_scan_bound_is_read_at_both_ends(tmp_path):
    from conversation_excerpt import conversation_excerpt
    from session_evidence import capture_gap_line, render_transcript

    first, last = _said("first"), _said("last")
    middle = [_tool_output(4000), _said("middle"), _tool_output(4000)]
    path = _transcript(tmp_path / "s.jsonl", first, *middle, last)

    text = conversation_excerpt(path, 100_000, scan=2000)

    dropped = sum(map(len, middle))
    assert capture_gap_line(dropped) in str(text)
    assert render_transcript(str(text)).split("\n\n")[::2] == [
        "**assistant:** first",
        "**assistant:** last",
    ]


def test_a_transcript_shortened_while_it_is_read_is_refused(tmp_path, monkeypatch):
    import conversation_excerpt

    path = _transcript(tmp_path / "s.jsonl", _said("first"))

    def shorten(*_window: object) -> list[object]:
        os.truncate(path, 1)
        return []

    monkeypatch.setattr(conversation_excerpt, "_said_between", shorten)

    with pytest.raises(ValueError, match="changed while it was read"):
        conversation_excerpt.conversation_excerpt(path, 1000)


@pytest.fixture
def vault(tmp_path, monkeypatch) -> Path:
    """A vault whose records are written straight to disk."""
    import complete_session_records

    root = tmp_path / "vault"
    (root / "knowledge" / "raw" / "sessions").mkdir(parents=True)

    def write(vault: Path, fields: dict[str, object], text: str) -> Path:
        return _store(vault, str(fields["captured_at"])[:10], dict(fields), text)

    monkeypatch.setattr(complete_session_records, "write_session_evidence", write)
    return root


def _store(vault: Path, day: str, fields: dict[str, object], text: str) -> Path:
    from session_evidence import evidence_relative_path, render_session_document

    path = vault / evidence_relative_path(day, str(fields["session"]))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render_session_document(fields, text), encoding="utf-8")
    return path


def _cut_record(vault: Path, day: str = DAY, session: str = "s1") -> Path:
    from session_evidence import capture_gap_line

    fields = {
        "session": session,
        "project": "sample",
        "host": "claude",
        "event": "pre_compact",
        "captured_at": f"{day}T10:00:00-03:00",
    }
    return _store(vault, day, fields, _said("start") + capture_gap_line(9) + "\n" + _said("end"))


def _complete(vault: Path, root: Path, *, apply: bool = True):
    from complete_session_records import complete

    return complete(vault, (root,), apply=apply, today=DAY)


def _names(vault: Path) -> list[str]:
    base = vault / "knowledge" / "raw" / "sessions"
    return sorted(path.relative_to(base).as_posix() for path in base.rglob("*.md"))


def _long_turns(count: int) -> list[str]:
    return [_said(f"turn {index} " + "w" * 1000) for index in range(count)]


def test_a_conversation_that_fits_replaces_the_cut_record(vault, tmp_path):
    record = _cut_record(vault)
    _transcript(tmp_path / "t" / "s1.jsonl", _said("start"), _said("middle"), _said("end"))

    outcome = _complete(vault, tmp_path / "t")

    text = record.read_text(encoding="utf-8")
    assert (outcome.replaced, outcome.parts, _names(vault)) == (1, 0, [f"{DAY}/s1.md"])
    assert "**assistant:** middle" in text and "not captured" not in text
    assert "project: sample\nhost: claude\nevent: pre_compact\n" in text


def test_a_longer_conversation_is_kept_in_parts_beside_the_cut_record(vault, tmp_path):
    record = _cut_record(vault)
    before = record.read_text(encoding="utf-8")
    _transcript(tmp_path / "t" / "s1.jsonl", *_long_turns(800))

    outcome = _complete(vault, tmp_path / "t")

    assert outcome.parts == 2
    assert _names(vault) == [f"{DAY}/s1-part-01.md", f"{DAY}/s1-part-02.md", f"{DAY}/s1.md"]
    assert record.read_text(encoding="utf-8") == before
    kept = "".join(
        (vault / "knowledge/raw/sessions" / name).read_text(encoding="utf-8")
        for name in _names(vault)[:2]
    )
    assert [index for index in range(800) if f"turn {index} " not in kept] == []


def test_a_second_night_writes_only_what_the_session_added(vault, tmp_path):
    _cut_record(vault, "2026-12-21")
    transcript = tmp_path / "t" / "s1.jsonl"
    _transcript(transcript, *_long_turns(800))
    _complete(vault, tmp_path / "t")
    again = _complete(vault, tmp_path / "t")

    _cut_record(vault)
    _transcript(transcript, *_long_turns(1200))
    grown = _complete(vault, tmp_path / "t")

    assert (again.parts, again.current) == (0, 1)
    assert grown.parts == 2
    assert [name for name in _names(vault) if name.startswith(DAY)] == [
        f"{DAY}/s1-part-02.md",
        f"{DAY}/s1-part-03.md",
        f"{DAY}/s1.md",
    ]


def test_the_first_part_the_importer_wrote_is_recognised(vault, tmp_path):
    from backfill_sessions import _transcript_parts

    path = _transcript(tmp_path / "t" / "s1.jsonl", *_long_turns(800))
    parts = _transcript_parts(path)
    _store(vault, "2026-12-20", {"session": "s1"}, parts[0])
    _store(vault, "2026-12-20", {"session": "s1-part-02"}, parts[1])
    _cut_record(vault)

    outcome = _complete(vault, tmp_path / "t")

    assert (outcome.parts, outcome.current) == (0, 1)


def test_what_cannot_be_completed_is_left_and_counted(vault, tmp_path):
    record = _cut_record(vault)
    before = record.read_text(encoding="utf-8")
    _cut_record(vault, "2026-10-01", "old")

    outcome = _complete(vault, tmp_path / "t")

    assert (outcome.cut, outcome.no_transcript, outcome.replaced) == (1, 1, 0)
    assert record.read_text(encoding="utf-8") == before


def test_a_plan_writes_nothing(vault, tmp_path):
    record = _cut_record(vault)
    before = record.read_text(encoding="utf-8")
    _transcript(tmp_path / "t" / "s1.jsonl", _said("start"), _said("middle"))

    outcome = _complete(vault, tmp_path / "t", apply=False)

    assert (outcome.replaced, record.read_text(encoding="utf-8")) == (1, before)


@pytest.mark.parametrize(
    "name", ["s1.jsonl", "0f8fad5b-d9cb-469f-a165-70867728950e/logs/transcript_full.jsonl"]
)
def test_a_transcript_is_found_by_its_session(tmp_path, name):
    from complete_session_records import transcripts_by_session

    path = _transcript(tmp_path / name, _said("hello"))
    _transcript(tmp_path / "s1" / "subagents" / "agent-1.jsonl", _said("not this one"))
    wanted = {"s1", "0f8fad5b-d9cb-469f-a165-70867728950e"}

    assert path in transcripts_by_session((tmp_path,), wanted).values()


def test_the_nightly_completes_records_before_it_reads_them():
    import scheduled_nightly

    labels = [step.label for step in scheduled_nightly._opening_steps()]

    assert labels.index("work") < labels.index("complete_records") < labels.index("episodes")


def test_the_detached_path_keeps_the_start_of_a_large_transcript(tmp_path, monkeypatch):
    import flush_memory
    from session_evidence import render_transcript

    path = _transcript(tmp_path / "s.jsonl", _said("start"), _tool_output(5000), _said("end"))
    monkeypatch.setattr(flush_memory, "_transcript_path_allowed", lambda _path: True)
    monkeypatch.setattr(flush_memory, "MAX_RECORD_CHARS", 1000)

    text = flush_memory._transcript_for_record(path)

    assert render_transcript(text) == "**assistant:** start\n\n**assistant:** end"
