# A capture carries the conversation, and the nightly completes what it could not

A capture is bounded: the evidence in one capture intent may take 900 KiB. The bound was spent on the raw transcript, so a larger file gave its first and last 450 KiB and lost the middle. A raw transcript is almost all tool output, which a session record never keeps. Measured on 2026-12-22 on the owner's machine: 489 of 689 transcripts of the last month were over the bound, 946 of 1,410 stored records were cut, and the conversation inside a transcript over the bound was 27 KB in the middle case. Only 12 conversations did not fit in one record.

## Decision

- **A capture over the bound carries the conversation, not the file.** `conversation_excerpt.py` reads the transcript line by line and keeps, for each line, exactly what the record renders from it, as one `capture_conversation` line. A smaller transcript is carried as before.
- **Head and tail are taken only from a conversation that does not fit in one record**, on whole messages, with the same `capture_gap` line between them.
- **A capture reads at most 64 MiB of the file**, 32 MiB from each end. This takes under half a second, and a hook has little time.
- **The nightly completes the records that say they were cut** (`complete_session_records.py`), after the queue and before the consolidation. It reads the whole transcript. A conversation that fits replaces the cut record. A longer one is kept in parts beside it: `<session>-part-01`, `<session>-part-02`, and so on. A part that any day already holds is not written again.
- **The cut record of a very long session stays.** The next capture of the session writes that file again, so the parts must not depend on it.

## Consequences

- The capture of a long session is cheaper: 28 ms instead of 211 ms for the middle one, because redaction reads 63 KB instead of 866 KB. The intent on disk is smaller too.
- Between the capture and the nightly, a very long session has only its two ends.
- A session that grows for several days leaves its last, unfinished part in more than one day.
- A transcript that Claude Code deleted, 30 days after its last use, cannot complete its record.
- The consolidation still reads a bounded window of each record. This decision is about what is kept, not about how much of it the model reads.

## Considered Options

- A larger bound for a capture: rejected. The largest transcript is 236 MB, and the bound protects the hook and the intent.
- Several capture intents for one session: rejected. Each one is a task with its own model call, and every capture of a session would write all of them again.
- The capture worker reads the transcript by its path: rejected. The intent must hold its own evidence, because the file may be gone or different when the worker runs.
- Complete the records only in the nightly: rejected. Then two of three sessions would wait for the night for no reason.
