"""MEM-08: past transcripts become session records, once, on the operator's word."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import backfill_sessions  # noqa: E402

TRANSCRIPT = (
    '{"type":"user","message":{"role":"user","content":"why systemd and not cron?"}}\n'
    '{"type":"assistant","message":{"role":"assistant","content":'
    '[{"type":"text","text":"A user timer survives a reboot."}]}}\n'
)


def _vault(tmp_path: Path, monkeypatch) -> Path:
    vault = tmp_path / "vault"
    (vault / "knowledge/raw").mkdir(parents=True)
    monkeypatch.setenv("LLM_WIKI_ROOT", str(vault))
    monkeypatch.setenv("LLM_WIKI_STATE_ROOT", str(vault))
    return vault


def _transcript(tmp_path: Path, name: str, text: str, *, day: str = "2026-08-01") -> Path:
    source = tmp_path / "projects" / "demo"
    source.mkdir(parents=True, exist_ok=True)
    path = source / f"{name}.jsonl"
    path.write_text(text, encoding="utf-8")
    stamp = time.mktime(time.strptime(f"{day} 12:00:00", "%Y-%m-%d %H:%M:%S"))
    os.utime(path, (stamp, stamp))
    return path


def test_the_plan_writes_nothing_and_says_what_it_would_write(tmp_path, monkeypatch):
    vault = _vault(tmp_path, monkeypatch)
    _transcript(tmp_path, "s1", TRANSCRIPT)

    outcome = backfill_sessions.backfill(
        vault, (tmp_path / "projects",), apply=False
    )

    assert outcome.scanned == 1
    assert outcome.written == 1
    assert outcome.bytes_written > 0
    assert list((vault / "knowledge/raw").rglob("*.md")) == []


def test_a_record_is_written_under_the_day_the_session_ended(tmp_path, monkeypatch):
    vault = _vault(tmp_path, monkeypatch)
    _transcript(tmp_path, "s1", TRANSCRIPT, day="2026-08-01")

    outcome = backfill_sessions.backfill(vault, (tmp_path / "projects",), apply=True)

    record = vault / "knowledge/raw/sessions/2026-08-01/s1.md"
    assert outcome.written == 1
    assert record.exists()
    text = record.read_text(encoding="utf-8")
    assert "why systemd and not cron?" in text
    assert "source_authority: session" in text


def test_running_it_twice_writes_the_record_once(tmp_path, monkeypatch):
    vault = _vault(tmp_path, monkeypatch)
    _transcript(tmp_path, "s1", TRANSCRIPT)

    first = backfill_sessions.backfill(vault, (tmp_path / "projects",), apply=True)
    second = backfill_sessions.backfill(vault, (tmp_path / "projects",), apply=True)

    assert (first.written, first.present) == (1, 0)
    assert (second.written, second.present) == (0, 1)


def test_a_transcript_with_no_conversation_is_not_kept(tmp_path, monkeypatch):
    vault = _vault(tmp_path, monkeypatch)
    _transcript(tmp_path, "empty", '{"type":"system","content":"noise"}\n')

    outcome = backfill_sessions.backfill(vault, (tmp_path / "projects",), apply=True)

    assert (outcome.written, outcome.empty) == (0, 1)
    assert list((vault / "knowledge/raw").rglob("*.md")) == []


def test_a_refused_write_is_counted_and_named(tmp_path, monkeypatch):
    """The DLP boundary may refuse a record; the count must say so, not hide it."""
    vault = _vault(tmp_path, monkeypatch)
    _transcript(tmp_path, "secretish", TRANSCRIPT)
    monkeypatch.setattr(
        backfill_sessions, "write_session_evidence", lambda *args, **kwargs: None
    )

    outcome = backfill_sessions.backfill(vault, (tmp_path / "projects",), apply=True)

    assert outcome.refused == 1
    assert outcome.refused_sessions == ["secretish"]


def _said(text: str) -> str:
    return json.dumps({"type": "user", "message": {"role": "user", "content": text}}) + "\n"


def _tool_output(size: int) -> str:
    block = {"type": "tool_result", "content": "x" * size}
    return json.dumps({"type": "user", "message": {"role": "user", "content": [block]}}) + "\n"


def test_what_was_said_after_megabytes_of_tool_output_is_kept(tmp_path, monkeypatch):
    vault = _vault(tmp_path, monkeypatch)
    noise = _tool_output(backfill_sessions.MAX_TRANSCRIPT_BYTES)
    _transcript(tmp_path, "s1", _said("the question") + noise + _said("the late decision"))

    backfill_sessions.backfill(vault, (tmp_path / "projects",), apply=True)

    text = (vault / "knowledge/raw/sessions/2026-08-01/s1.md").read_text(encoding="utf-8")
    assert "the question" in text and "the late decision" in text


def test_a_conversation_longer_than_a_record_becomes_several(tmp_path, monkeypatch):
    vault = _vault(tmp_path, monkeypatch)
    monkeypatch.setattr(backfill_sessions, "PART_BYTES", 100)
    _transcript(tmp_path, "s1", "".join(_said(f"turn {n} " + "y" * 40) for n in range(5)))

    first = backfill_sessions.backfill(vault, (tmp_path / "projects",), apply=True)
    again = backfill_sessions.backfill(vault, (tmp_path / "projects",), apply=True)

    day = vault / "knowledge/raw/sessions/2026-08-01"
    names = ["s1", *(f"s1-part-0{number}" for number in range(2, 6))]
    records = [(day / f"{name}.md").read_text(encoding="utf-8") for name in names]
    assert len(list(day.glob("*.md"))) == 5
    assert all(f"turn {n} " in record for n, record in enumerate(records))
    assert (first.written, again.written, again.present) == (5, 0, 1)


def test_a_subagent_does_not_take_its_parents_record(tmp_path, monkeypatch):
    """Its file carries the parent's session id and sorts before the parent's own file."""
    vault = _vault(tmp_path, monkeypatch)
    parent = {"sessionId": "s1", **json.loads(_said("asked by the user"))}
    child = {"sessionId": "s1", **json.loads(_said("asked by the agent"))}
    path = _transcript(tmp_path, "s1", json.dumps(parent) + "\n")
    subagent = path.with_suffix("") / "subagents" / "agent-1.jsonl"
    subagent.parent.mkdir(parents=True)
    subagent.write_text(json.dumps(child) + "\n", encoding="utf-8")

    outcome = backfill_sessions.backfill(vault, (tmp_path / "projects",), apply=True)

    (record,) = (vault / "knowledge/raw/sessions").rglob("*.md")
    assert outcome.scanned == 1
    assert "asked by the user" in record.read_text(encoding="utf-8")


def test_a_claude_directory_with_another_name_is_still_claude():
    moved = Path("/srv/.claude-second/projects/demo/0199c0de.jsonl")
    rollout = Path("/moved/sessions/2026/12/01/rollout-2026-12-01T00-00-00-abc.jsonl")

    assert (backfill_sessions._host(moved), backfill_sessions._host(rollout)) == ("claude", "codex")


def test_a_record_names_its_project_even_after_the_worktree_is_gone(tmp_path, monkeypatch):
    vault = _vault(tmp_path, monkeypatch)
    repository = tmp_path / "code" / "Shop"
    subprocess.run(["git", "init", "-q", str(repository)], check=True)
    (vault / "knowledge/projects").mkdir(parents=True)
    (vault / "knowledge/projects/project-map.md").write_text(
        f"---\ntype: project-context\n---\n# Project map\n\n## shop\n\n- {repository}\n",
        encoding="utf-8",
    )
    gone = tmp_path / ".t3" / "worktrees" / "Shop" / "t3-1234"
    monkeypatch.setattr(
        "work_state.placement_of", lambda _vault, _directory: SimpleNamespace(project="shop")
    )
    named = [
        backfill_sessions._project(vault, str(place))
        for place in (repository, gone, gone.parent.parent / "Other" / "t3-1", tmp_path / "absent")
    ]

    assert named == ["shop", "shop", None, None]
