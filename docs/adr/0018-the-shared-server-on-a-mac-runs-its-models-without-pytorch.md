# The shared server on a Mac runs its models without PyTorch

ADR 0016 and ADR 0017 left the shared server at 1.3 GB while searches arrive and 0.6 GB when idle. On 2026-12-22 that memory was taken apart, one import and one load at a time. PyTorch, `transformers` and `sentence-transformers` take 280 MB before any weight is read. The question encoder and its tokenizer take 230 MB, and the reranker 650 MB. The server uses little of what those libraries do: it encodes short questions and scores passages.

## Decision

- **On an Apple-silicon Mac the shared server loads both models through MLX** (`scripts/mlx_models.py`), Apple's array library, with SentencePiece for the text. PyTorch is never imported there. They are the same two models at the same pinned revisions, read from the same files.
- **The reranker is held at 8 bits and the encoder at 16.** The word tables stay mapped from the weights files. Each tensor goes from the file to the GPU by itself, so loading never holds a whole model.
- **MLX is an extra of its own, `apple`, that the operator installs.** Without it, on any other machine, with another model or precision named in the environment, or when a load fails, the server uses the loaders of ADR 0016 and ADR 0017. A failed load says so in the server's log.
- **The reranker leaves memory as soon as the warm-up ends**, instead of 10 minutes later. The warm-up still runs it, because a search decides what it can afford from recorded costs.
- **Every other process is unchanged.** The nightly still encodes passages with `sentence-transformers`, and a stdio server keeps its loaders. Stored vectors stay as they are.

## Consequences

- Measured side by side on the real server, 24 questions each: 620 MB while searches arrive instead of 1,473 MB, and 222 MB after start-up instead of 1,301 MB. It accepts requests after 3.7 s instead of 9.9 s, and the median `recall` takes 1.08 s instead of 1.38 s on a busy machine.
- After a pause the server holds 0.2 GB instead of 0.8 GB, and the first search takes under a second.
- Results are the same where it counts. Of 90 Portuguese questions over English notes, the right note came first for 31 and in the first three for 38, exactly as before.
- Two implementations of one model exist now. The tests compare the small encoder with PyTorch's, and the tokens of both default models with their own tokenizer's. No other model was compared, so any other takes the older path.
- Until later on 2026-12-22 a text ending in a space or a newline got one extra token. It came from comparing with the raw `tokenizer.json`, while PyTorch's path reads through `transformers`, which adds none. Without it, the mean difference from PyTorch's scores over 300 pairs fell from 0.049 to 0.020.
- `apple` adds about 270 MB of disk and no other package.
- An update of the code does not install the extra. Until the operator does, nothing changes.

## Considered Options

- A worker process for the models, ended when idle: it frees everything, but needs a second process to supervise, and the first question after a pause pays for its start. MLX leaves too little behind to justify it.
- Core ML and ONNX Runtime: both need converted weights, so the pinned files would no longer be what runs.
- The reranker at 4 bits: less memory still, not adopted without a wider comparison of the order.
- MLX in every process: it would change stored vectors slightly and gain nothing where PyTorch is already loaded for bulk work.
