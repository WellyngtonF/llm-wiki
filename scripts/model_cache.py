"""Where a pinned model file sits in the local Hugging Face cache.

Importing `huggingface_hub` for this one question takes about 0.1 s, and the
health check asks it at every session start. The layout is the library's
documented one: `models--<org>--<name>/snapshots/<revision>/<file>`.
"""
from __future__ import annotations

import os
from pathlib import Path


def _named_directory(variable: str) -> Path | None:
    value = os.environ.get(variable, "").strip()
    if not value:
        return None
    return Path(os.path.expandvars(value)).expanduser()


def _home() -> Path:
    named = _named_directory("HF_HOME")
    if named is not None:
        return named
    return (_named_directory("XDG_CACHE_HOME") or Path.home() / ".cache") / "huggingface"


def hub_cache() -> Path:
    """The cache root, by the library's own order of settings."""
    return (
        _named_directory("HF_HUB_CACHE")
        or _named_directory("HUGGINGFACE_HUB_CACHE")
        or _home() / "hub"
    )


def cached_file(repo_id: str, revision: str, name: str) -> Path | None:
    """The file at that full revision, or None when the cache does not hold it."""
    folder = "models--" + repo_id.replace("/", "--")
    path = hub_cache() / folder / "snapshots" / revision / name
    return path if path.is_file() else None
