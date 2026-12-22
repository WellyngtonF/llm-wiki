"""The consolidation reads a record from its first word to its last, once (ADR 0026)."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

import consolidation_plan  # noqa: E402
import episode_consolidation as consolidation  # noqa: E402
from session_evidence import capture_gap_line, render_session_document  # noqa: E402

DAY = "2026-08-23"
NEXT = "2026-08-24"


class Night:
    """A vault, its state, and a model that remembers what it was asked."""

    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.root = root
        self.state: dict = {}
        self.prompts: list[str] = []
        self.replies: list[str] = []
        self.blocks: list[list[consolidation.Lesson]] = []
        monkeypatch.setattr(consolidation, "update_state", lambda mutate: mutate(self.state))
        monkeypatch.setattr(consolidation, "_write_block", self._write)

    def _write(self, day, lessons, moment, key) -> Path:
        self.blocks.append(lessons)
        return Path("daily.md")

    def _answer(self, prompt: str) -> str:
        self.prompts.append(prompt)
        return self.replies.pop(0) if self.replies else "[]"

    def record(self, day: str, name: str, turns: list[str], **fields: str) -> Path:
        path = self.root / "knowledge/raw/sessions" / day / f"{name}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        header = {"session": name, "event": "stop", **fields}
        lines = [_turn(turn) if not turn.startswith("{") else turn for turn in turns]
        path.write_text(render_session_document(header, "\n".join(lines)), encoding="utf-8")
        return path

    def run(self, today: str = NEXT) -> list[str]:
        """One pass over the pending days; the prompts it asked."""
        self.prompts = []
        pending = consolidation.pending_days(self.root, self.state, today, include_today=True)
        for day in pending:
            consolidation.consolidate_day(self.root, day, call=self._answer, state=self.state)
        return self.prompts


def _turn(text: str) -> str:
    content = [{"type": "text", "text": text}]
    return json.dumps({"type": "assistant", "message": {"role": "assistant", "content": content}})


def _turns(label: str, count: int, size: int = 4_000) -> list[str]:
    return [f"{label}-{index:04d} " + "work " * (size // 5) for index in range(count)]


@pytest.fixture
def night(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Night:
    return Night(tmp_path, monkeypatch)


def _times_read(prompts: list[str], label: str, count: int) -> set[int]:
    text = "\n".join(prompts)
    return {text.count(f"{label}-{index:04d} ") for index in range(count)}


def test_a_record_larger_than_a_prompt_is_read_whole_in_several(night: Night) -> None:
    night.record(DAY, "long", _turns("long", 110))

    prompts = night.run()

    assert len(prompts) == 3
    assert _times_read(prompts, "long", 110) == {1}


def test_no_prompt_is_larger_than_its_bound(night: Night) -> None:
    for index in range(9):
        night.record(DAY, f"s{index}", _turns(f"s{index}", 11))

    prompts = night.run()

    overhead = 5_000
    assert max(map(len, prompts)) < consolidation_plan.MAX_PROMPT_CHARS + overhead
    assert all(_times_read(prompts, f"s{index}", 11) == {1} for index in range(9))


def test_one_block_longer_than_a_prompt_is_still_read_to_its_end(night: Night) -> None:
    night.record(DAY, "wall", ["x" * 450_000 + " the-end"])

    prompts = night.run()

    assert len(prompts) == 3
    assert "the-end" in prompts[-1]


def test_a_lesson_from_the_middle_of_a_long_record_is_kept(night: Night) -> None:
    night.record(DAY, "long", _turns("long", 110))
    item = {"kind": "lesson", "text": "It holds.", "quote": "long-0060 work", "session": "long"}
    night.replies = ["[]", json.dumps([item]), "[]"]

    night.run()

    assert [[lesson.session for lesson in block] for block in night.blocks] == [["long"]]


def test_a_session_that_goes_on_the_next_day_is_read_from_where_it_stopped(night: Night) -> None:
    night.record(DAY, "s", _turns("s", 5), captured_at=f"{DAY}T20:00:00")
    night.run()
    night.record(NEXT, "s", _turns("s", 8), captured_at=f"{NEXT}T10:00:00")

    prompts = night.run()

    assert len(prompts) == 1
    assert "s-0004 " not in prompts[0]
    assert _times_read(prompts, "s", 8) == {0, 1}
    assert consolidation_plan.CONTINUED_NOTE in prompts[0]


def test_a_session_that_goes_on_after_the_pass_reopens_its_day(night: Night) -> None:
    night.record(DAY, "other", _turns("other", 2))
    night.record(DAY, "s", _turns("s", 5))
    night.run()
    assert night.run() == []
    night.record(DAY, "s", _turns("s", 6), event="session_end")

    prompts = night.run()

    assert [prompt.count("=== session ") for prompt in prompts] == [1]
    assert "s-0005 " in prompts[0] and "s-0004 " not in prompts[0]
    assert night.run() == []


def test_a_new_record_in_a_closed_day_is_the_only_one_read(night: Night) -> None:
    for index in range(consolidation_plan.MAX_RECORDS):
        night.record(DAY, f"m{index:02d}", [f"early {index}"])
    night.run()
    night.record(DAY, "a-late-one", ["late"])

    prompts = night.run()

    assert [prompt.count("=== session ") for prompt in prompts] == [1]
    assert "=== session a-late-one ===" in prompts[0]


def test_a_record_written_again_without_new_text_costs_no_call(night: Night) -> None:
    night.record(DAY, "s", ["done"])
    night.run()
    night.record(DAY, "s", ["done"], event="a_longer_event_name")

    assert night.run() == []
    assert consolidation.pending_days(night.root, night.state, NEXT) == []


def test_a_record_whose_beginning_changed_is_read_again(night: Night) -> None:
    """A cut record that was completed holds text nobody read."""
    night.record(DAY, "s", ["start", capture_gap_line(900), "end"])
    night.run()
    night.record(DAY, "s", ["start", "the middle", "end"])

    prompts = night.run()

    assert len(prompts) == 1
    assert "the middle" in prompts[0] and "start" in prompts[0]


def test_a_cut_record_is_not_read_beside_its_parts(night: Night) -> None:
    night.record(DAY, "s", ["start", capture_gap_line(900), "end"])
    night.record(DAY, "s-part-01", ["start", "the middle"])
    night.record(DAY, "s-part-02", ["end"])

    prompts = night.run()

    assert [prompt.count("=== session ") for prompt in prompts] == [2]
    assert "=== session s ===" not in prompts[0]
    assert night.run() == []


def test_a_batch_that_failed_is_asked_again_and_the_answered_ones_are_not(night: Night) -> None:
    night.record(DAY, "long", _turns("long", 110))
    night.replies = ["[]", "not json", "[]"]
    first = night.run()

    second = night.run()

    assert len(first) == 3
    assert second == [first[1]]
    assert night.run() == []


def test_a_day_read_out_of_order_is_not_read_twice(night: Night) -> None:
    """The next day held the same session, longer, and was read first."""
    night.record(NEXT, "s", _turns("s", 8))
    night.run()
    night.record(DAY, "s", _turns("s", 5))

    assert night.run() == []


def test_old_days_drop_their_marks_and_stay_closed(night: Night) -> None:
    night.record("2026-01-05", "s", ["done"])
    night.record(DAY, "s", ["done"])
    night.run()

    stored = night.state["consolidated_session_days"]["2026-01-05"]

    assert "read" not in stored
    assert consolidation.pending_days(night.root, night.state, NEXT) == []


def test_a_long_block_said_again_is_sent_once(night: Night) -> None:
    order = "Follow the plan of the cycle. " * 20
    night.record(DAY, "a", [order, "first answer", order, "second answer", "yes", "yes"])
    night.record(DAY, "b", [order, "third answer"])

    text = "\n".join(night.run())

    assert text.count(order.strip()) == 1
    assert all(f"{word} answer" in text for word in ("first", "second", "third"))
    assert text.count("yes") == 2
    assert night.run() == []


def test_a_repeat_does_not_change_what_a_failed_batch_asks(night: Night) -> None:
    turns = _turns("long", 110)
    night.record(DAY, "long", [*turns, turns[0], "the last word"])
    night.replies = ["[]", "[]", "not json"]
    first = night.run()

    second = night.run()

    assert second == [first[2]]
    assert "the last word" in second[0]


def test_the_newest_pending_day_goes_first(night: Night, monkeypatch: pytest.MonkeyPatch) -> None:
    night.record(DAY, "s", ["one"])
    night.record(NEXT, "t", ["two"])
    monkeypatch.setattr(consolidation, "_safe_state", lambda: night.state)
    args = consolidation.parse_args(["--all-pending", "--vault", str(night.root)])

    assert consolidation._selected_days(args) == [NEXT, DAY]


def test_every_lesson_of_a_dense_prompt_is_kept(night: Night) -> None:
    night.record(DAY, "s", [f"fact number {index}." for index in range(16)])
    items = [
        {"kind": "lesson", "text": f"Fact {index}.", "quote": f"fact number {index}."}
        for index in range(16)
    ]
    night.replies = [json.dumps(items)]

    night.run()

    assert [len(block) for block in night.blocks] == [16]
