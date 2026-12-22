# A capture intent is stored compressed

A session that is captured leaves one file under `run/capture-intents/`: its record as canonical JSON, up to 1 MiB. It stays until a terminal record proves what became of it, so a vault in daily use holds a few thousand. On 2026-12-22 one held 1.4 GB of them, nearly all of it conversation text.

## Decision

- **The file is that JSON compressed with gzip**, at its fastest level and without a time stamp (`scripts/capture_intent_file.py`). The path, the name and the 1 MiB limit of the JSON stay.
- **The queue's digest and size are those of the file.** Every check, export and purge of an intent keeps comparing bytes, and does not need to know what is inside. Only the capture worker inflates it, never past 1 MiB.
- **What older releases wrote stays as it is and still reads.** Their digests are recorded in the queue and in terminal records, so rewriting them would rewrite evidence. They leave by the retention they already have.
- **A record published twice keeps the bytes of the first time.** The producer looks at the file already there before it compresses, so a new release, or another build of zlib, cannot turn a repeat into a conflict.

## Consequences

- 150 real captures take 28% of the space. Compressing one takes about 10 ms in the hook, and writes, hashes and syncs 0.6 MB less, twice.
- `zcat` shows a file to a person; an editor does not.
- An older release cannot read a file written by this one. Going back means letting the worker finish the captures first.

## Considered Options

- gzip level 6: 23% of the space, for 23 ms of the hook's time.
- Digest and size of the JSON, with the file as an encoding of it: every reader, the doctor and the export would have to inflate before it could check anything.
- Compressing the existing files too: it saves more on the first day and rewrites evidence. Not done.
