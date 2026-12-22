# A dead writer frees its lock at once

A lease was taken over only when it had lapsed and the operating system said its process was gone. The hosts kill a hook that ran too long, so a hook killed inside a write shut the one Markdown writer gate for up to 30 s. No other hook may live that long, so every one that came meanwhile gave up: measured with real hooks, 8 of them in a row lost their record. The second half of the proof is enough by itself: a process that is gone, named by its PID and start time, cannot write again.

## Decision

- **The lease of a dead `markdown-writer`, `project` or `capture` owner is taken over at once** (`OwnershipRegistry._owner_is_provably_dead`). Their whole work happens inside their own process.
- **Every other role still waits for its lease to lapse.** The nightly, the weekly, the compile, the queue worker and the language servers start processes that can outlive them, and the lease is the time those get to end.
- **Only on macOS and Windows, and only for an owner recorded by the same system.** On Linux a container has its own PID numbers and shares the host's boot id, so from outside it a running owner looks gone. There the lease still has to lapse.
- **Doubt is an ordinary live lease.** While the lease has not lapsed, a probe that cannot settle answers `owner_busy`, so a waiter keeps waiting. After it lapsed, `owner_liveness_unknown` refuses as before.

## Consequences

- After a hook dies holding the gate, the next one writes in 0.16 s, not 30 s, and nothing is lost in between.
- The next writer finishes the dead one's transaction while the project lease it was written under is still valid. A checkpoint killed at any step of its write is finished by the next checkpoint.
- Asking the system costs about 7 µs for each attempt of a waiter.
- The formats of the lease and its rows did not change.

## Considered Options

- A shorter lease: a live writer on a busy machine would lose its gate, and its heartbeat would write more often.
- The same rule for every role: a pass killed in the middle could meet its own surviving child.
- Recording the PID namespace on Linux: it changes the recorded identity of every owner. It can be added if the wait is ever measured there.
