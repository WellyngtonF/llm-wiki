"""When this process began loading, for a hook that has to finish before its host cancels it.

Imported before the heavy modules: on a busy machine they cost more than the hook's work.
"""
from __future__ import annotations

import time

LOADED_AT = time.monotonic()
