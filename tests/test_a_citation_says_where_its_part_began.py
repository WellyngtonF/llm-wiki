"""A citation names a block and its offset, so the part's start is known at once.

The search hashed every slice from every start of a day; the starts that would
put the cited block elsewhere cannot be the answer and are now tried last.
"""

import hashlib
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import evidence_resolver  # noqa: E402
from evidence_resolver import compile_part_slice, daily_entries  # noqa: E402

BLOCKS = [
    f"## [10:0{day}:00] session\n\n".encode() + f"Fact {day}. ".encode() * 900
    for day in range(1, 6)
]
DAY = b"\n\n".join(BLOCKS) + b"\n"


@pytest.fixture(autouse=True)
def _fresh_memos(monkeypatch):
    for name in ("_PART_SLICE_MEMO", "_SLICE_INDEX", "_SOURCE_ENTRIES"):
        monkeypatch.setattr(evidence_resolver, name, type(getattr(evidence_resolver, name))())


@pytest.fixture
def hashed(monkeypatch):
    starts = []
    whole = evidence_resolver._hash_slices

    def counted(content, start, index, **rest):
        starts.append(start)
        return whole(content, start, index, **rest)

    monkeypatch.setattr(evidence_resolver, "_hash_slices", counted)
    return starts


def _part():
    """The last part of the day, the block it begins with, and where it starts."""
    start = evidence_resolver._daily_part_bounds(DAY)[-1][0]
    block = next(name for name, first, last in daily_entries(DAY) if first <= start < last)
    return DAY[start:], block, start


def _digest(value):
    return hashlib.sha256(value).hexdigest()


def test_the_start_the_citation_points_at_is_the_only_one_hashed(hashed):
    part, block, start = _part()
    assert start > 0

    assert compile_part_slice(DAY, _digest(part), cited=(block, 0)) == part
    assert hashed == [start]


def test_without_a_citation_the_earlier_starts_are_hashed_too(hashed):
    part, _block, start = _part()

    assert compile_part_slice(DAY, _digest(part)) == part
    assert len(hashed) > 1 and hashed[-1] == start


@pytest.mark.parametrize("cited", [("no-such-block", 0), ("no-such-block", 10**9)])
def test_a_citation_that_points_nowhere_still_finds_its_part(cited):
    part, _block, _start = _part()

    assert compile_part_slice(DAY, _digest(part), cited=cited) == part


def test_a_citation_that_points_at_the_wrong_start_still_finds_its_part():
    part, _block, _start = _part()
    first = daily_entries(DAY)[0][0]

    assert compile_part_slice(DAY, _digest(part), cited=(first, 0)) == part


def test_a_part_the_day_never_held_is_refused_after_one_full_search(hashed):
    _part_bytes, block, _start = _part()

    assert compile_part_slice(DAY, _digest(b"never written"), cited=(block, 0)) is None
    once = len(hashed)
    assert once == len(set(hashed))
    assert compile_part_slice(DAY, _digest(b"nor this"), cited=(block, 0)) is None
    assert len(hashed) == once


def test_a_day_that_is_not_text_is_searched_whole():
    day = DAY + b"\xff\n"
    start = evidence_resolver._daily_part_bounds(day)[-1][0]

    assert compile_part_slice(day, _digest(day[start:]), cited=("any", 0)) == day[start:]
