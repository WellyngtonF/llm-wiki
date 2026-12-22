"""The image before an append is the one the last append stored after it."""
from __future__ import annotations

import lzma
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

    assert compressed == [b"two\n"]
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

    assert compressed == [b"one\n", b"two\n"]
    assert markdown_transaction._image_bytes(_image(second, "before")) == b"one\n"


def test_a_file_edited_by_hand_gets_an_image_of_its_own(day) -> None:
    path, append, compressed = day
    append("one")
    path.write_bytes(b"edited\n")
    second = append("two")

    assert compressed == [b"edited\n", b"two\n"]
    assert markdown_transaction._image_bytes(_image(second, "before")) == b"edited\n"


def test_an_image_grown_by_appends_is_one_any_reader_can_inflate(day) -> None:
    path, append, compressed = day
    whole = 0
    for turn in range(2 * markdown_transaction._MOST_IMAGE_STREAMS + 2):
        image = _image(append(f"line {turn}"), "after").read_bytes()
        whole += compressed == [path.read_bytes()]

        assert lzma.decompress(image) == path.read_bytes()
        assert markdown_transaction.staged_image_content(image, 4096) == path.read_bytes()
        assert image.count(b"\xfd7zXZ\x00") <= markdown_transaction._MOST_IMAGE_STREAMS
    # The first one, and each time the streams reached their bound.
    assert whole == 3


def test_a_bound_covers_every_stream_of_an_image() -> None:
    image = markdown_transaction._compressed_image(b"x" * 60)
    with pytest.raises(ValueError, match="exceeds its bound"):
        markdown_transaction.staged_image_content(image * 2, 100)
    with pytest.raises(ValueError):
        markdown_transaction.staged_image_content(image + image[:-8], 200)


@pytest.mark.parametrize("tail", [b"not a stream", b"\xfd7zXZ\x00cut", b"\x00" * 4])
def test_bytes_after_a_held_image_are_read_as_a_fresh_reader_would(tail) -> None:
    images = markdown_transaction._InflatedImages()
    image = markdown_transaction._compressed_image(b"held\n")
    images.content_of(image)

    def outcome(inflate) -> object:
        try:
            return inflate(image + tail)
        except lzma.LZMAError as error:
            return str(error)

    assert outcome(images.content_of) == outcome(lzma.decompress)
