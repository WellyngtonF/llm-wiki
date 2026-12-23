"""One prompt without a usable answer costs that prompt, not every day after it (ADR 0026)."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

import consolidation_plan  # noqa: E402
import episode_consolidation as consolidation  # noqa: E402
import llm_client  # noqa: E402

OLD, NEW = "2026-08-23", "2026-08-24"
BLOCKED = consolidation.AnswerBlocked("blocked")


class Night:
    """A vault, its state, and a provider that gives the replies it is told to."""

    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.root = root
        self.state: dict = {}
        self.replies: list[object] = []
        self.asked = 0
        monkeypatch.setattr(consolidation, "update_state", lambda mutate: mutate(self.state))
        monkeypatch.setattr(consolidation, "_safe_state", lambda: self.state)
        monkeypatch.setattr(consolidation.consolidate_day, "__kwdefaults__", {
            **consolidation.consolidate_day.__kwdefaults__, "call": self._answer,
        })

    def _answer(self, _prompt: str) -> str | None:
        self.asked += 1
        reply = self.replies.pop(0) if self.replies else "[]"
        if isinstance(reply, Exception):
            raise reply
        return reply

    def records(self, day: str, count: int = 1) -> None:
        directory = self.root / "knowledge/raw/sessions" / day
        directory.mkdir(parents=True)
        for index in range(count):
            text = f"# S{index}\n\nuser: {day} line {index}\n"
            (directory / f"s{day}-{index:03d}.md").write_text(text, encoding="utf-8")

    def run(self, *replies: object) -> int:
        self.replies, self.asked = list(replies), 0
        return consolidation.main(["--all-pending", "--vault", str(self.root)])

    def closed(self) -> set[str]:
        return set(self.state.get("consolidated_session_days", {}))


@pytest.fixture
def night(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Night:
    return Night(tmp_path, monkeypatch)


def test_a_blocked_answer_is_asked_for_once_more(night):
    night.records(NEW)

    assert (night.run(BLOCKED, "[]"), night.asked, night.closed()) == (0, 2, {NEW})


def test_a_batch_blocked_twice_leaves_the_older_day_its_turn(night):
    night.records(NEW)
    night.records(OLD)

    assert (night.run(BLOCKED, BLOCKED, "[]"), night.closed()) == (0, {OLD})
    assert (night.run("[]"), night.closed()) == (0, {OLD, NEW})


def test_a_batch_blocked_every_night_is_given_up(night):
    night.records(NEW)

    for _ in range(consolidation.MAX_BATCH_ATTEMPTS):
        assert night.closed() == set()
        night.run(BLOCKED, BLOCKED)

    assert night.closed() == {NEW}


def test_one_silent_prompt_costs_neither_the_batch_after_it_nor_the_older_day(night):
    night.records(NEW, consolidation_plan.MAX_RECORDS + 1)
    night.records(OLD)

    assert (night.run(None, "[]", "[]"), night.closed()) == (0, {OLD})
    # Only the prompt nobody answered is asked again.
    assert (night.run("[]"), night.asked, night.closed()) == (0, 1, {OLD, NEW})


def test_a_silent_provider_stops_the_run_and_costs_no_batch_an_attempt(night):
    for day in ("2026-08-22", OLD, NEW):
        night.records(day)

    for _ in range(consolidation.MAX_BATCH_ATTEMPTS + 1):
        assert (night.run(None, None), night.asked) == (1, 2)

    assert (night.run(), night.closed()) == (0, {"2026-08-22", OLD, NEW})


def test_a_night_whose_only_prompt_got_no_answer_is_a_failed_step(night):
    night.records(NEW)

    assert (night.run(None), night.closed()) == (1, set())


def test_no_second_question_after_the_time_is_up(night):
    asked = []

    def call(_prompt: str) -> str:
        asked.append(1)
        raise BLOCKED

    with pytest.raises(consolidation.AnswerBlocked):
        consolidation._asked_again_when_blocked(call, "records", deadline=0.0)
    assert len(asked) == 1


# Built here, so no file of the repository holds something that looks like a secret.
SETTING = "ServiceToken" + ":SkipLocalRenewal"


@pytest.mark.parametrize("answer, blocked", [(f"keep `{SETTING}` on", True), ("[]", False), ("", False)])
def test_only_an_answer_the_boundary_refused_is_called_blocked(monkeypatch, answer, blocked):
    monkeypatch.setenv("MEMORY_LLM_PROVIDER", "fake")
    monkeypatch.setenv("MEMORY_LLM_FAKE_RESPONSE", answer)

    assert llm_client.answer_was_blocked(llm_client.call_llm_outcome("records")) is blocked
