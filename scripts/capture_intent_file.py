"""How a capture intent is stored: its canonical JSON, compressed (ADR 0019).

The digest and the size the queue records are those of the stored bytes, so every
check of an intent file works without reading what is inside. Only the capture
worker needs the JSON, and it asks for it here.
"""
from __future__ import annotations

import gzip
import zlib

from memory_state import MAX_CAPTURE_INTENT_BYTES

GZIP_MAGIC = b"\x1f\x8b"
_GZIP_WINDOW = 16 + zlib.MAX_WBITS
# The hook waits for this. Level 1 leaves 28% of the bytes in 10 ms; level 6
# leaves 23% in 23 ms.
_LEVEL = 1


def stored(encoded: bytes) -> bytes:
    """The bytes to write for an intent. No time stamp, so they repeat."""
    return gzip.compress(encoded, _LEVEL, mtime=0)


def readable(data: bytes) -> bytes:
    """The canonical JSON of a stored intent, compressed or from an older release."""
    if not data.startswith(GZIP_MAGIC):
        return data
    inflater = zlib.decompressobj(_GZIP_WINDOW)
    try:
        encoded = inflater.decompress(data, MAX_CAPTURE_INTENT_BYTES + 1)
    except zlib.error as error:
        raise ValueError("capture intent is not readable gzip") from error
    if len(encoded) > MAX_CAPTURE_INTENT_BYTES:
        raise ValueError("capture intent exceeds its byte limit")
    if not inflater.eof or inflater.unused_data:
        raise ValueError("capture intent gzip is incomplete")
    return encoded
