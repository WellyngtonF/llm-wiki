"""The cycle collector is off while a generation is built, and back afterwards."""

import gc
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import evidence_graph_builder  # noqa: E402
from code_extractor import ExtractionLimits, _Collector  # noqa: E402


def test_the_collector_returns_when_the_last_build_ends():
    assert gc.isenabled()
    with evidence_graph_builder._cycles_left_alone():
        with evidence_graph_builder._cycles_left_alone():
            assert not gc.isenabled()
        assert not gc.isenabled()
    assert gc.isenabled()


def test_a_build_that_fails_gives_it_back_too():
    with pytest.raises(ValueError), evidence_graph_builder._cycles_left_alone():
        raise ValueError
    assert gc.isenabled()


def test_a_collector_that_was_off_stays_off():
    gc.disable()
    try:
        with evidence_graph_builder._cycles_left_alone():
            pass
        assert not gc.isenabled()
    finally:
        gc.enable()


def test_an_extraction_looks_at_its_stop_condition_now_and_then():
    asked = []
    collector = _Collector((), "r", ExtractionLimits(), None, lambda: bool(asked.append(1)))
    asked.clear()
    for _ in range(1024):
        collector.glance_at_stop()
    assert len(asked) == 4
    collector.check_stop()
    assert len(asked) == 5
