# The consolidation reads every record whole, and each text once

The nightly consolidation turns a day of session records into lessons. A prompt had 200,000 characters shared by up to twelve records, so each record gave about 16,000: its beginning and its end. The middle of a long session was kept on disk and never became a note. ADR 0025 made the records whole, so this window was now the only thing that hid the middle.

A record was also read again when nothing in it was new. A session that lasts several days gives one record under each day, and each one starts from the beginning. A record that arrived in a closed day made the whole day be read again.

## Decision

- **A record is read from its first word to its last.** `consolidation_plan.py` cuts a record larger than one prompt into pieces, after a whole block of text, and packs small records together. A prompt keeps its two bounds: 200,000 characters and twelve pieces.
- **The day stores how far each record was read**: a length, a digest of that beginning, and the size of the file. The next record of the same session, on the same day or on another, is read from there. When the beginning is different, the record is read from its start.
- **A record that grew after its day was closed reopens the day**, and only the new end is read. Before this, work done after the evening pass was lost when the session did not go on the next day.
- **A cut record that has its parts beside it is not read.** The parts hold all of it.
- **A long block the day already said word for word is sent once.** An agent that is woken every few minutes gets the same instructions every time. On one real day this was 14% of the text.
- **A prompt may give 24 lessons**, not 8. A prompt full of whole records gave 9 to 16 on real days, and the ones after the eighth were dropped.
- **The newest pending day is read first.** A day with a very long session takes several nights, and the days after it must not wait.
- **The nightly step may start new calls for 900 seconds**, not 180. A call takes about 40 seconds, so this is the twenty calls one run may make for a day.

- **One prompt without an answer does not stop the run** (added 2026-12-23). The DLP boundary refuses an answer that holds something like a secret. A setting named `…Token:…` is enough, and the model writes it in some answers and not in others. Such an answer is asked for once more, then counted against its batch, as an unreadable reply is. A prompt nobody answered waits for the next night and is not counted. Two of those in a row, on one day or on two, mean the provider is down: the run stops and the step fails.

## Consequences

- The model reads more: on the owner's machine an ordinary day needs one to six calls instead of one to three. A day with a very long session can need several nights.
- A day closed before this change has no marks. It stays closed, and its records are not read again by themselves. If a new record reopens it, all of it is read.
- The marks are kept for 31 days. A session resumed after that is read from its start.

## Considered Options

- Keep the window and enlarge it: rejected. Any window hides the middle of some session.
- Summarize each piece first and consolidate the summaries: rejected. A lesson must quote the record, and a summary is one more model call with nothing to quote.
- Remember finished batches only, as before: rejected. One new record changes every batch after it.
