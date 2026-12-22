# An append holds one gate

2026-12-22

## What was wrong

A hook writes a breadcrumb with `append_knowledge`: recover, read the daily
file, prepare a transaction, apply it. Each step took the writer gate for itself
and gave it back. Between the read and the apply the gate was free. When another
hook wrote there, the apply found other bytes than the ones it had read, the
attempt was quarantined with `precondition_failed`, and the append started over.

That is safe while there is time to start over. A hook has three seconds. On a
busy machine the retries used them up and the breadcrumb was dropped.

On the owner's vault, 2026-12-22: 24 attempts were refused. 15 had a committed
retry. 9 did not: one belonged to a project checkpoint that was committed by its
next attempt, and 8 to seven breadcrumbs that never reached the daily file.

A second, smaller loss had the same root. A read that saw the file change under
it raised a plain `ValueError`, which the append did not retry. Two breadcrumbs
were lost that way the same day.

## What changed

- `append_knowledge` holds one gate from the recovery to the apply. The gate is
  reentrant, so the steps inside did not change. `append_captured_knowledge`
  already worked this way.
- A file that changes under a read raises `TargetChangedWhileReadError`, and the
  append reads again. Only an editor, which takes no gate, can still cause it.
- The image stored after an append is the image before it plus one more `.xz`
  stream that holds only the appended bytes. Before, the whole daily file was
  compressed again for each line. After 16 streams the image is compressed whole
  again, so the added streams stay a small part of it.

The third change pays for the first. One gate over the whole append is held for
longer than the apply alone was, and compressing the file was the largest part of
that time.

The files stay plain `.xz`: `lzma.decompress` reads several streams as one.
`staged_image_content`, which doctor uses, read only the first stream and now
reads all of them.

## Measurements

One append to a 639 KB daily file, median of 22, two runs each:

| | before | after |
|---|---|---|
| normal priority | 50 and 57 ms | 21 and 39 ms |
| background priority | 212 and 189 ms | 104 and 100 ms |
| gate entries | 4 | 1 |
| gate held, background priority | 44 and 36 ms | 84 and 80 ms |

Six hooks at a time, background priority, 22 s, two runs each, same machine:

| | before | after |
|---|---|---|
| hooks finished | 143 | 265 |
| median hook | 1.7 and 1.9 s | 0.96 and 0.93 s |
| breadcrumbs dropped | 13 | 0 |
| refused attempts | 261 | 0 |

A checkpoint that runs beside the hooks can still time out waiting for a lock
under this load, before and after. Its event stays pending and the next hook
commits it.

## Not done

An append opens about 25 SQLite connections, and each one checks the identity of
the database file. That is now the largest part of what is left. Sharing one
connection would weaken that check, so it was left alone.
