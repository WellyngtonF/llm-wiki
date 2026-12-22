"""The fast reader answers only where it answers the same as `yaml.safe_load`."""

import sys
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import corpus_snapshot  # noqa: E402

READ = [
    'type: decision\ntitle: "Olá: mundo"\ntags: [a, "b c"]\nconfidence: high\n',
    "timestamp: 2026-12-01T23:29:08.290723Z\nvalid_to: 2026-12-31\n",
    "sources:\n  - one\n  - two: 2\nempty:\ncount: 010\nyes: no\n",
    "description: >-\n  folded\n  text\n",
    "a: &x 1\nb: *x\n",
    "tag: !\n",
    "",
]
REFUSED = [
    "title: Fix: x\n",
    "sourc\te: a\n",
    "tags: [a, b?]\n",
    "tags: [a\n",
    "\ufeffa: 1",
    "a: !!python/object:os.system {}\n",
]


@pytest.mark.parametrize("text", READ)
def test_a_header_has_the_value_the_reference_reader_gives(text):
    assert corpus_snapshot._yaml_value(text) == yaml.safe_load(text)


@pytest.mark.parametrize("text", REFUSED)
def test_a_damaged_header_has_the_same_answer_or_the_same_problem(text):
    def outcome(read):
        try:
            return read(text)
        except yaml.YAMLError as error:
            return type(error)

    assert outcome(corpus_snapshot._yaml_value) == outcome(yaml.safe_load)


def test_a_plain_header_does_not_reach_the_slow_reader(monkeypatch):
    if corpus_snapshot._FAST_YAML is None:
        pytest.skip("this PyYAML was built without libyaml")
    monkeypatch.setattr(yaml, "safe_load", lambda _text: pytest.fail("read twice"))
    assert corpus_snapshot._yaml_value("type: qa\n") == {"type": "qa"}


def test_without_libyaml_the_slow_reader_answers(monkeypatch):
    monkeypatch.setattr(corpus_snapshot, "_FAST_YAML", None)
    assert corpus_snapshot._yaml_value("type: qa\n") == {"type": "qa"}
