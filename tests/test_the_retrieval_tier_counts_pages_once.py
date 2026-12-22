"""The page count behind the retrieval tier: the curated pages, and nothing else."""

from __future__ import annotations

import os

import lookup_mode
import pytest
from vault_editorial import EDITORIAL_NAMES


@pytest.fixture
def notes(tmp_path, monkeypatch):
    directory = tmp_path / "knowledge" / "notes"
    directory.mkdir(parents=True)
    monkeypatch.setattr(lookup_mode, "WIKI", directory)
    return directory


def test_no_notes_directory_is_no_pages(tmp_path, monkeypatch):
    monkeypatch.setattr(lookup_mode, "WIKI", tmp_path / "missing")
    assert lookup_mode.count_wiki_pages() == 0


def test_only_curated_pages_count_at_any_depth(notes):
    (notes / "deep" / "er").mkdir(parents=True)
    for name in ("a.md", "deep/b.md", "deep/er/c.md", "picture.png", "deep/d.txt"):
        (notes / name).write_text("x", encoding="utf-8")
    for name in EDITORIAL_NAMES:
        (notes / name).write_text("x", encoding="utf-8")
    assert lookup_mode.count_wiki_pages() == 3
    (notes / "e.md").write_text("x", encoding="utf-8")
    assert lookup_mode.count_wiki_pages() == 4


def test_a_template_directory_holds_no_pages(notes):
    (notes / "projects" / "_template").mkdir(parents=True)
    (notes / "projects" / "_template" / "a.md").write_text("x", encoding="utf-8")
    assert lookup_mode.count_wiki_pages() == 0


@pytest.mark.skipif(os.name == "nt", reason="symlinks need a privilege on Windows")
def test_a_linked_directory_is_not_walked(notes, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "a.md").write_text("x", encoding="utf-8")
    (notes / "linked").symlink_to(outside, target_is_directory=True)
    assert lookup_mode.count_wiki_pages() == 0
