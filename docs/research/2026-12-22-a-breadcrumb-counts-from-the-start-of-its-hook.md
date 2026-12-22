# A breadcrumb counts from the start of its hook

Dated 2026-12-22. Files: `scripts/daily_log_append.py`, `scripts/integration_adapter.py`,
`scripts/hook_clock.py`, `scripts/markdown_transaction.py`, `scripts/doctor.py`.

## What was seen

Hooks logged `project checkpoint: TimeoutError: timed out waiting for the global Markdown
writer gate` nine times in one day. Read from the ledger of the owner's vault:

- In at least three of the nine windows nothing at all was committed for about 30 s, and
  one tool breadcrumb stayed open for exactly that time. 30 s is the lease of the gate: the
  hook writing the breadcrumb had died holding it, and a dead owner is reclaimed only after
  its lease lapses.
- Since 2026-12-07, 61 of 11,572 committed breadcrumb transactions lasted 20 s or more, and
  1 of 1,479 project checkpoints did. The checkpoints were bounded by
  `2026-09-26-a-hook-never-starts-a-write-it-cannot-finish.md`; the breadcrumb was not.
- The stuck breadcrumbs opened their transaction a median 2.9 s after the append began. The
  others opened it after 1.3 s.

The other windows were ordinary waits: a compile was publishing, or the hook had little of
its own time left. No checkpoint was lost. The event is enqueued before the wait and the
next hook writes it; every reserved checkpoint in the ledger is committed.

## Why

A breadcrumb has 3 s to append, inside a host timeout of 5 s. The 3 s began when the append
began. On a busy machine the interpreter, the imports and the deduplication claim can take
more than 2 s before that, so the append was still allowed to start a write when the host
was about to cancel the hook.

## The fix

- The hook's clock starts before the adapter's heavy imports (`hook_clock.LOADED_AT`), for
  the breadcrumb and for the checkpoint.
- Inside a hook, no append budget reaches past the hook's own deadline minus 0.5 s
  (`BREADCRUMB_WRITE_SECONDS`). Nine in ten breadcrumb transactions take under 0.3 s.
- A checkpoint that waited for the gate, or for its project's lease, is logged as
  `project checkpoint contention`. It stays pending, so it is a lost race and not a failure.

## Measured

Real hook processes on a slow CPU (`taskpolicy -b`), killed at 5 s, one lab vault per
variant, all variants running at the same time for 40-50 s:

| Hooks at once per vault | Code | Killed by the host | Gate held by a dead hook | Breadcrumbs written |
|---|---|---|---|---|
| 5 | before | 17 of 49 | 12.9 s | 28 |
| 5 | after | 0 of 59 | 0 s | 37 |
| 7 | before | 54 of 59 | 29.0 s | 7 |
| 7 | after | 6 of 68 | 0 s | 28 |
| 9 | before | 87 of 91 | 40.2 s | 5 |
| 9 | after | 27 of 99 | 0 s | 14 |

A last start 0 s or 1 s before the deadline also held no gate. At 0 s more hooks were killed
(14 against 6 with seven at once), and at 1 s fewer breadcrumbs were written (16 against 28).

## Not changed

A hook killed for another reason still holds the gate until its lease lapses. Reclaiming at
once from a process that is provably dead changes the proof rule every actor shares, so it
still needs its own decision.

That decision came the same day: `docs/adr/0023-a-dead-writer-frees-its-lock-at-once.md`.
