"""The image before an append is the one the last append stored after it."""
from __future__ import annotations

import time
from pathlib import Path

import markdown_transaction
import pytest
from markdown_transaction import MarkdownCoordinator

_DAY = "knowledge/daily/2026-08-25.md"


@pytest.fixture
def day(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    root = tmp_path / "vault"
    (root / "knowledge/daily").mkdir(parents=True)
    coordinator = MarkdownCoordinator(root, tmp_path / "state")
    compressed: list[bytes] = []
    compress = markdown_transaction._compressed_image
    monkeypatch.setattr(
        markdown_transaction,
        "_compressed_image",
        lambda content: compressed.append(content) or compress(content),
    )

    def append(name: str):
        compressed.clear()
        record = markdown_transaction._append_until_committed(
            coordinator, name, _DAY, f"{name}\n".encode(), deadline=time.monotonic() + 60,
            cancelled=None,
        )
        return coordinator.transaction_root / record.id

    return root / _DAY, append, compressed


def _image(folder: Path, side: str) -> Path:
    return folder / side / "000000.bin"


def test_only_the_new_text_is_compressed(day) -> None:
    _path, append, compressed = day
    first = append("one")
    second = append("two")

    assert compressed == [b"one\ntwo\n"]
    assert _image(second, "before").read_bytes() == _image(first, "after").read_bytes()


@pytest.mark.parametrize("damage", ["pruned", "broken", "other"])
def test_an_image_that_is_not_the_text_is_not_reused(day, damage) -> None:
    _path, append, compressed = day
    stored = _image(append("one"), "after")
    if damage == "pruned":
        stored.unlink()
    elif damage == "broken":
        stored.write_bytes(stored.read_bytes()[:-8])
    else:
        stored.write_bytes(markdown_transaction._compressed_image(b"something else\n"))

    second = append("two")

    assert compressed == [b"one\n", b"one\ntwo\n"]
    assert markdown_transaction._image_bytes(_image(second, "before")) == b"one\n"


def test_a_file_edited_by_hand_gets_an_image_of_its_own(day) -> None:
    path, append, compressed = day
    append("one")
    path.write_bytes(b"edited\n")
    second = append("two")

    assert compressed == [b"edited\n", b"edited\ntwo\n"]
    assert markdown_transaction._image_bytes(_image(second, "before")) == b"edited\n"
