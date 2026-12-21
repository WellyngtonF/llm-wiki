"""One digest for the live knowledge pages a compile read as its targets.

A compile reads every live page as a possible target and must not commit over a
page that changed after it was read. It used to say so with one precondition per
page: about 770 hashes, 105 KB in every compile transaction. Those rows are a
permanent ledger, because an archived daily carries a copy of the transaction
that consumed it, so the hashes were never retired. 2 282 compiles had written
180 MiB of them when the ledger crossed its bound on 2026-12-16 and every writer
was refused. One digest over the same pages protects the same thing.

The check is the one the per-page hashes made: every page read is unchanged and
still there, and a page added since is no concern of this precondition. That
needs to know which pages were read, so the precondition carries a four-byte
fingerprint of each path, about 4 KB for 770 pages. Two paths that share one
only make the check stricter, never looser. See
`docs/adr/0014-the-transaction-ledger-is-permanent.md`.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import re
from collections.abc import Mapping
from pathlib import Path

from bounded_io import MAX_KNOWLEDGE_PAGE_BYTES, read_stable_bytes
from reliable_memory import canonical_json_bytes, sha256_bytes

SCHEMA_VERSION = "knowledge-tree/v1"
NOTES_ROOT = "knowledge/notes"
MAX_KNOWLEDGE_TREE_PAGES = 10_000
ABSENT = "absent"

_FIELDS = frozenset({"schema_version", "pages", "sha256", "members"})
_FINGERPRINT_BYTES = 4
_DIGEST = re.compile(r"[0-9a-f]{64}")


def live_knowledge_pages(notes_root: Path) -> list[Path]:
    """Every live page under the notes root; an `archive` folder holds none."""
    if not notes_root.exists():
        return []
    return [
        path
        for path in sorted(notes_root.rglob("*.md"))
        if "archive" not in path.relative_to(notes_root).parts
    ]


def is_knowledge_tree_path(relative: str) -> bool:
    """Whether a vault-relative path is one the tree would count when present."""
    prefix = NOTES_ROOT + "/"
    if not relative.startswith(prefix) or not relative.endswith(".md"):
        return False
    return "archive" not in relative[len(prefix) :].split("/")[:-1]


def _fingerprint(path: str) -> bytes:
    return hashlib.sha256(path.encode("utf-8")).digest()[:_FINGERPRINT_BYTES]


def _members(paths: list[str]) -> str:
    return base64.b64encode(b"".join(sorted(map(_fingerprint, paths)))).decode("ascii")


def _member_set(members: str) -> frozenset[bytes]:
    raw = base64.b64decode(members.encode("ascii"), validate=True)
    return frozenset(
        raw[start : start + _FINGERPRINT_BYTES]
        for start in range(0, len(raw), _FINGERPRINT_BYTES)
    )


def knowledge_tree_precondition(entries: Mapping[str, str]) -> dict[str, object]:
    """The precondition naming these pages: their count, members and one digest."""
    if len(entries) > MAX_KNOWLEDGE_TREE_PAGES:
        raise ValueError("knowledge tree exceeds the page limit")
    paths = sorted(entries)
    listed = [[path, entries[path]] for path in paths]
    return {
        "schema_version": SCHEMA_VERSION,
        "pages": len(listed),
        "sha256": sha256_bytes(canonical_json_bytes(listed)),
        "members": _members(paths),
    }


def _valid_members(members: object, pages: int) -> bool:
    if not isinstance(members, str):
        return False
    try:
        raw = base64.b64decode(members.encode("ascii"), validate=True)
    except (binascii.Error, UnicodeEncodeError):
        return False
    if len(raw) != pages * _FINGERPRINT_BYTES:
        return False
    chunks = [
        raw[start : start + _FINGERPRINT_BYTES]
        for start in range(0, len(raw), _FINGERPRINT_BYTES)
    ]
    return chunks == sorted(chunks)


def validate_knowledge_tree(value: object) -> dict[str, object]:
    if not isinstance(value, Mapping) or set(value) != _FIELDS:
        raise ValueError("knowledge tree precondition fields are invalid")
    pages = value["pages"]
    if (
        value["schema_version"] != SCHEMA_VERSION
        or isinstance(pages, bool)
        or not isinstance(pages, int)
        or not 0 <= pages <= MAX_KNOWLEDGE_TREE_PAGES
        or not isinstance(value["sha256"], str)
        or not _DIGEST.fullmatch(value["sha256"])
        or not _valid_members(value["members"], pages)
    ):
        raise ValueError("knowledge tree precondition is invalid")
    return {
        "schema_version": SCHEMA_VERSION,
        "pages": pages,
        "sha256": value["sha256"],
        "members": value["members"],
    }


def snapshot_knowledge_tree(vault: Path) -> dict[str, str]:
    """The live pages as they are on disk now: vault-relative path to sha256."""
    vault = Path(vault)
    pages = live_knowledge_pages(vault / NOTES_ROOT)
    if len(pages) > MAX_KNOWLEDGE_TREE_PAGES:
        raise ValueError("knowledge tree exceeds the page limit")
    return {
        path.relative_to(vault).as_posix(): sha256_bytes(
            read_stable_bytes(path, MAX_KNOWLEDGE_PAGE_BYTES, label="knowledge page")
        )
        for path in pages
    }


def knowledge_tree_matches(
    expected: Mapping[str, object],
    current: Mapping[str, str],
    operation_states: Mapping[str, tuple[str, str]],
) -> bool:
    """Whether every page the precondition named is unchanged and still there.

    A page outside it, added since, is not its concern. A page this
    transaction writes may already hold its after state, when a recovery
    resumes an apply; it is counted as the before state it replaced.
    """
    pages = dict(current)
    for path, (before, after) in operation_states.items():
        if not is_knowledge_tree_path(path) or before == after:
            continue
        if pages.get(path, ABSENT) != after:
            continue
        if before == ABSENT:
            pages.pop(path, None)
        else:
            pages[path] = before
    members = _member_set(str(expected["members"]))
    named = {path: digest for path, digest in pages.items() if _fingerprint(path) in members}
    return knowledge_tree_precondition(named) == dict(expected)
