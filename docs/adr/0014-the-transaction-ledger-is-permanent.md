# The transaction ledger is permanent, so each row is kept small

Every runtime SQLite database was read under one bound of 256 MiB. On 2026-12-16 the transaction coordinator, `run/markdown-transactions-v3.sqlite3`, crossed it. Adoption validation then refused the file with `runtime file must be a bounded regular file`. That refused every Markdown writer: the nightly could not take its fence, the compile stopped, and every session capture was logged as lost. This went on for five days before anyone looked. The message named no file and no size, so it read like a permission problem.

Nothing ever removed a row from the ledger. `prune` removes the before and after images of a settled transaction after two days and marks the row, but it keeps the row. That is deliberate. An archived daily (a BagIt package) carries a copy of the compile transaction that consumed it, preconditions included, and every later validation compares that copy with the live row (`evidence_resolver._require_authority_coordinator`). If the row is deleted, validation says "transaction is missing". If its preconditions are rewritten, validation says "does not match coordinator". So the rows are permanent evidence.

What made them large was one precondition per live knowledge page in every compile: about 770 hashes, 105 KB per compile. 2,282 compiles had written 180 MiB of them, out of 256 MiB.

## Decision

- **The ledger is permanent.** Coordinator rows are not deleted and their recorded content is not rewritten. Rows already written stay as they are.
- **A compile records one `knowledge_tree` precondition instead of one hash per page** (`scripts/knowledge_tree.py`). It holds the number of pages, one digest over their paths and hashes, and a 4-byte fingerprint of each path: about 4 KB for 770 pages. The coordinator re-reads the live pages when it checks the precondition, as it does for `claim_tree_manifest`. The check is the same as before. Every page the compile read must be unchanged and still present. A page added since is not its concern. A page the transaction writes itself is counted as the before state it replaced. A page the compile writes still gets its own precondition.
- **The coordinator has its own bound of 4 GiB** (`reliable_memory.MAX_COORDINATOR_DB_BYTES`). Every other runtime database keeps 256 MiB. Adoption validation, runtime-deletion checks and doctor read the ledger under the larger bound.
- **Doctor warns before the bound.** The `transactions` check reports `degraded` from 75% of the bound and `error` past it. Both messages name the size and this ADR. An oversized runtime file now names itself and its size.

## Consequences

- An installed vault that is over 256 MiB becomes writable again as soon as this code is deployed. No repair or migration is needed.
- Before this change the ledger grew by about 4.5 MiB a day, and that rate grew with the vault. After it, the ledger grows by roughly 0.7 GiB a year at the current capture rate. That rate is measured from the rows that were not compile preconditions. At that rate the warning arrives years from now, not days.
- Adoption validation runs `PRAGMA integrity_check` on the ledger once per process, so every hook pays for it. That took 0.3 s at 256 MiB, and it grows linearly with the file. This is part of why doctor warns at 75% rather than at the bound.
  Since 2026-12-22 a process remembers a sound answer for as long as the file's identity, size and timestamps do not change (`reliable_memory.database_structure_sound`). Until then one hook ran the check up to three times on the same bytes. A fault is never remembered, and a file written in the last 20 ms or read on Windows is always checked again.
  Since the same day the hooks and the compile also accept a check another process passed in the last hour (ADR 0021).
- A compile that also carries a `claim_tree_manifest` still stores one entry per page in it. Those were 181 of the 2,282 large rows. That manifest is re-read on every publication attempt and has its own retry design, so it is left as it is.
- The ledger still has no retirement. Retiring old rows would need archived bags that no longer validate against the live coordinator, which is a separate decision. When doctor warns, that decision is due.

## Considered Options

- Delete committed rows past a retention window: rejected. It breaks validation of archived dailies, and the checkpoint tables hold foreign keys to transaction rows.
- Replace the preconditions of pruned rows with `{}`: rejected for the same reason. A test on a copy of the ledger showed it would shrink the file to 86 MiB.
- Raise the bound alone: rejected. The ledger would keep growing at a rate that rises with the vault, and the same wall would come back.
- One digest without the path fingerprints: rejected. It cannot tell an added page from a changed one, so a compile would be refused on every retry whenever another writer created a note in the meantime. The retry exists for exactly that case (2026-09-02).
- Rebuild the digest from disk on each publication attempt: rejected. A page the compile read and did not write could change and still be committed over.
