# A full ledger check answers for an hour

ADR 0014 made the transaction ledger permanent, and every process that opened it to write read the whole file first (`PRAGMA integrity_check` and `foreign_key_check`). On 2026-12-22 that was 0.13 s of CPU, half of what a hook that records costs, about 1,100 times a day. The cost follows the number of rows, so it grew by about 3.5 ms per process with each active day.

## Decision

- **Hooks, the capture worker and the compile accept a full check that passed in the last hour** (`reliable_memory.recent_check_is_enough`). They are the processes that run many times an hour. The receipt is `cache/checked-<database>-<question>.json`: the time, the file's device and inode, and its size. The queue database, checked on the same opens, follows the same rule. The schema, the adoption records and the file's identity are still checked on every open.
- **Every other process still reads the whole file.** The entry point has to ask for the receipt, so the nightly, doctor, adoption, repair and backup neither accept it nor write it.
- **Only a pass is remembered.** A file that was replaced or became shorter, a receipt from the future and one that cannot be read all mean a full check.

## Consequences

- A damaged old row can go unnoticed by those processes for up to an hour. SQLite still refuses a damaged page that a write touches.
- Deleting `cache/` costs one full check.
- The growth named in ADR 0014 now costs at most one check an hour, not one per hook.

## Considered Options

- `PRAGMA quick_check`: the cost follows the rows, so it saves little, and it does not compare indexes with their tables.
- Compacting the old rows: it saves disk and only a tenth of the check, and it rewrites recorded evidence.
- A check only in the nightly: damage could be written on top of for a whole day.
