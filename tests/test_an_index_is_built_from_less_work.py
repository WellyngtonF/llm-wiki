"""Shortcuts of the index build give what the long way gave."""

from __future__ import annotations

import ast
import json
import unicodedata

import code_extractor
import pytest
from reliable_memory import canonical_json_bytes


@pytest.mark.parametrize(
    "source",
    ["name", "a.b", "a.b.c.d", "a().b", "a[0].b.c", "'x'.join", "(1).real", "a" + ".b" * 62],
)
def test_a_callee_reads_as_ast_would_write_it(source):
    node = ast.parse(source, mode="eval").body
    assert code_extractor._expression_text(node) == ast.unparse(node)


def test_a_dotted_chain_past_the_depth_limit_is_still_refused():
    limit = code_extractor.MAX_EXPRESSION_DEPTH
    for attributes in range(limit - 3, limit + 3):
        node = ast.parse("a" + ".b" * attributes, mode="eval").body
        refused = code_extractor._expression_text(node) == code_extractor._TOO_DEEP_TEXT
        assert refused is code_extractor._expression_too_deep(node)


def test_the_walk_drops_only_nodes_that_hold_nothing():
    tree = ast.parse(
        "import os\nfrom a import b as c\n"
        "@d(1)\nclass K(B, m=f()):\n    x: int = -g(h, *i, **j)\n"
        "    def n(self, p=q()) -> r[s]:\n        return [t(u) for u in v if not w or u < 3]\n"
        "match z:\n    case {'k': y} if o(): pass\n"
    )
    for node in ast.walk(tree):
        kept = code_extractor._inner_nodes(node)
        dropped = [child for child in ast.iter_child_nodes(node) if child not in kept]
        assert kept == [child for child in ast.iter_child_nodes(node) if child in kept]
        for child in dropped:
            wanted = (ast.ClassDef, ast.Call, ast.Import, ast.ImportFrom, ast.FunctionDef)
            assert not any(isinstance(inner, wanted) for inner in ast.walk(child))


def test_parameters_are_the_same_on_the_second_question():
    node = {"kind": "method", "metadata": {"signature": "(self, a: dict[str, int], b: int)"}}
    first = code_extractor._bound_parameters(node)
    first.append("a caller may change its own list")
    assert code_extractor._bound_parameters(node) == ["a", "b"]


def test_a_text_check_refuses_what_it_always_refused():
    from graph_storable import valid_graph_text

    assert valid_graph_text("caf\u00e9\ttab \u2028", 12)
    for refused in ("", "a\x00", "a\rb", "a\nb", "toolong", None, 7, b"a"):
        assert not valid_graph_text(refused, 6)


def test_canonical_json_composes_text_wherever_it_stands():
    apart = "e\u0301"
    whole = unicodedata.normalize("NFC", apart)
    encoded = canonical_json_bytes({apart: [apart, {"plain": apart}], "n": 1, "t": True})
    assert encoded == canonical_json_bytes({whole: [whole, {"plain": whole}], "n": 1, "t": True})
    assert json.loads(encoded) == {whole: [whole, {"plain": whole}], "n": 1, "t": True}
