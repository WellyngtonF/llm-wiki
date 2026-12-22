"""A directory scan is classified in one pass, with the answer each entry gets alone."""

from __future__ import annotations

import os
import sys

import doctor
import pytest


@pytest.mark.skipif(sys.platform == "win32", reason="needs symlinks and a named pipe")
def test_a_listing_agrees_with_the_single_entry_check(tmp_path):
    root = tmp_path / "state"
    outside = tmp_path / "elsewhere"
    root.mkdir()
    outside.mkdir()
    (outside / "stray").write_text("x", encoding="utf-8")
    (root / "file").write_text("x", encoding="utf-8")
    (root / "folder").mkdir()
    (root / "link").symlink_to(root / "file")
    (root / "borrowed").symlink_to(outside)
    os.mkfifo(root / "pipe")
    entries = [
        root / "file",
        root / "folder",
        root / "link",
        root / "pipe",
        root / "gone",
        root / "borrowed" / "stray",
        root / "file" / "below",
    ]

    kinds = list(doctor._listed_kinds(entries, root))

    assert kinds == [doctor._safe_kind(entry, root)[0] for entry in entries]
    assert kinds == [
        "regular", "directory", "symlink", "special", "missing", "outside", "unsafe"
    ]
