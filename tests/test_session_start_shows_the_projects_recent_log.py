"""Session start shows what its own project did last, and a health note that is true.

The daily excerpt was the first section to go under the character ceiling, so on a vault
with any health finding no session ever saw it. When it did fit, it came from whichever
project wrote last. The health note took the room: it carried whole diagnoses, and it
said the nightly had failed after every successful night, because the report is written
one step before the nightly records its success.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import session_start_context as start  # noqa: E402

BREADCRUMBS = (
    "<!-- llm-wiki-operation:" + "a" * 64 + " -->\n"
    "- `[10:00:01] tool | claude | 01234567 | product-b/api | Bash` ls\n"
    "- `[10:00:02] prompt | 01234567 | product-b/api` go on\n"
)


def _entry(time: str, project: str | None, body: str) -> str:
    label = f"- Project: `{project}`\n" if project else ""
    return f"## [{time}] session-end | some-session\n{label}\n{body}\n\n"


@pytest.fixture
def daily(tmp_path, monkeypatch):
    monkeypatch.setattr(start, "DAILY_DIR", tmp_path)

    def write(day: str, *entries: str) -> None:
        (tmp_path / f"{day}.md").write_text(f"# {day}\n\n" + "".join(entries), encoding="utf-8")

    return write


def test_the_excerpt_is_the_sessions_own_project(daily) -> None:
    daily(
        "2026-01-10",
        _entry("09:00:00", "product-a", "**Decisions made**\n- older choice"),
        _entry("10:00:00", "product-a", "**Decisions made**\n- newest choice"),
        _entry("11:00:00", "product-b", "- another project's choice"),
    )

    text = start._daily_section_text("product-a/api")

    assert text.startswith("## Latest daily log of `product-a`: 2026-01-10.md\n")
    assert "newest choice" in text
    assert "older choice" not in text
    assert "another project" not in text


def test_an_earlier_day_answers_when_the_project_was_quiet_today(daily) -> None:
    daily("2026-01-08", _entry("09:00:00", "product-a", "- two days before"))
    daily("2026-01-10", _entry("09:00:00", "product-b", "- today, elsewhere"))

    assert "two days before" in start._daily_section_text("product-a/api")


def test_a_project_with_no_recent_entry_gets_no_section(daily) -> None:
    daily("2026-01-10", _entry("09:00:00", "product-b", "- today, elsewhere"))

    assert start._daily_section_text("product-a/api") == ""


def test_a_session_with_no_project_gets_the_newest_entry(daily) -> None:
    daily("2026-01-10", _entry("09:00:00", "product-b", "- today, elsewhere"))

    assert "today, elsewhere" in start._daily_section_text(None)


def test_tool_lines_are_not_an_entry(daily) -> None:
    daily(
        "2026-01-10",
        _entry("09:00:00", "product-a", "- the real entry"),
        _entry("10:00:00", "product-a", BREADCRUMBS),
    )

    text = start._daily_section_text("product-a/api")

    assert "the real entry" in text
    assert "llm-wiki-operation" not in text
    assert "| Bash`" not in text


def test_a_long_entry_is_clipped_to_the_bound_and_counted(daily) -> None:
    body = "**Decisions made**\n- " + "x" * 5000 + "\n- second\n- third"
    daily("2026-01-10", _entry("09:00:00", "product-a", body))

    lines = start._daily_section_text("product-a/api").splitlines()
    excerpt = lines[3:]

    assert excerpt[-2].endswith("x…")
    assert excerpt[-1] == "… (+2 more lines)"
    assert len("\n".join(excerpt[:-1])) <= start.DAILY_EXCERPT_MAX_CHARS


def test_only_the_end_of_a_huge_day_is_read(daily, monkeypatch) -> None:
    monkeypatch.setattr(start, "DAILY_TAIL_BYTES", 400)
    daily(
        "2026-01-10",
        _entry("08:00:00", "product-a", "- " + "é" * 2000),
        _entry("09:00:00", "product-a", "- the newest entry"),
    )

    assert "the newest entry" in start._daily_section_text("product-a/api")


def _report(tmp_path: Path, monkeypatch, checks: list[dict], nightly: str) -> str:
    monkeypatch.setattr(start, "STATE_ROOT", tmp_path)
    (tmp_path / "logs").mkdir()
    (tmp_path / "run").mkdir()
    (tmp_path / "logs" / "doctor-report.json").write_text(
        json.dumps(
            {
                "written_at": datetime.now(timezone.utc).isoformat(),
                "report": {"overall_status": "error", "checks": checks},
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "run" / "state.json").write_text(
        json.dumps({"last_nightly_status": nightly, "last_nightly_date": "2026-01-10"}),
        encoding="utf-8",
    )
    return start.health_block()


NIGHTLY_FAILED = {
    "id": "scheduler",
    "status": "error",
    "message": "Last nightly maintenance failed.",
    "details": {"last_nightly_status": "failed", "state_error": None},
}


def test_a_night_that_succeeded_is_not_reported_as_failed(tmp_path, monkeypatch) -> None:
    assert _report(tmp_path, monkeypatch, [NIGHTLY_FAILED], "success") == ""


def test_a_night_that_failed_is_reported_once(tmp_path, monkeypatch) -> None:
    block = _report(tmp_path, monkeypatch, [NIGHTLY_FAILED], "failed")

    assert block.startswith("## Health\n\n**The nightly maintenance is failing.**")
    assert "Last nightly maintenance failed" not in block


def test_another_scheduler_finding_is_kept(tmp_path, monkeypatch) -> None:
    stale = {**NIGHTLY_FAILED, "message": "Nightly maintenance is stale.", "details": {}}

    assert "Nightly maintenance is stale" in _report(tmp_path, monkeypatch, [stale], "success")


def test_a_finding_is_its_first_sentence(tmp_path, monkeypatch) -> None:
    capture = {
        "id": "capture",
        "status": "degraded",
        "message": "5 capture(s) were lost. 56 write(s) were deferred. " + "More detail. " * 40,
    }
    wordy = {"id": "queue", "status": "degraded", "message": "w" * 900}

    block = _report(tmp_path, monkeypatch, [capture, wordy], "success")

    assert "capture (degraded): 5 capture(s) were lost;" in block
    assert "deferred" not in block
    assert "w" * (start.MAX_FINDING_CHARS + 1) not in block


def test_the_daily_log_outlives_the_index_and_the_vault_log() -> None:
    items = start._context_items(
        [("daily", "D" * 700), ("index", "I" * 200), ("log", "L" * 200), ("advisory", "A" * 200)]
    )

    dropped = [item.item_id for item in start._drop_order(items)]

    assert dropped == ["session:log", "session:index", "session:daily", "session:advisory"]
