# The reranker runs on Apple's GPU, and leaves memory when idle

The cross-encoder is on by default, but on macOS it never ran: its precision, int8 dynamic quantisation, has no engine there, so every search kept the fused order. That order is weakest where a question and the notes are in different languages. On 2026-12-22, on an Apple-silicon Mac, 90 Portuguese questions were asked about English notes, and 86 of them reached this stage. The right note came first for 4 of the 86, and for 31 once the model ran in half precision on the GPU and read 20 candidates.

Loaded the ordinary way, that model takes the process up to 2.4 GB more, which would undo ADR 0016.

## Decision

- **On a Mac with Metal the reranker runs in half precision on the GPU and reads 20 candidates** (`scripts/reranker_metal.py`). Everywhere else it stays int8 on the CPU, with ten. `LLMWIKI_RERANKER_PRECISION=fp32` and `LLMWIKI_RERANKER_MODEL=off` keep their meaning.
- **It is the same model at the same pinned revision, held in less memory.** The word table, 256M of 568M parameters, stays mapped from the weights file. Passages are padded to a multiple of 128 tokens, because Metal keeps one compiled graph per input shape and never evicts it. The question encoder's tokenizer is reused.
- **It leaves memory after 10 minutes without a search** (`scripts/idle_release.py`), and the next search loads it again. One thread sleeps for this while the model is loaded. It ends with the model or when the process stops.

## Consequences

- The shared server holds 1.3 GB while searches arrive and 0.6 GB when idle, measured through the real server.
- A `recall` takes about 0.6 s instead of 0.1 s. The first one after a pause took 0.7 s with the weights file in the system's cache. Without it, the load alone can take about 2 s.
- A stdio server on macOS holds the same model for itself, for 10 minutes after it starts and after each search. One more reason to use the shared server.
- The compile loads nothing new. Its contradiction check reranks on other systems, but keeps the fused order on macOS, as it always has. It now takes its query vectors from the shared server too (ADR 0016).
- The reranker cannot help when the right note is not among the 20 candidates, which was so for 48 of the 86 questions.
- Sharing the tokenizer holds only for the two default models. They gave the same tokens for 1,014 passages. Any other reranker loads its own.

## Considered Options

- A smaller model, `mmarco-mMiniLMv2-L12-H384-v1`: about 0.13 GB, but the right note came first for 23 of the 86.
- `bge-reranker-base`: 26 of the 86.
- Int8 weights on the GPU: twice as slow, and no less memory.
- Full precision on the CPU: minutes for what takes seconds.
- Keep it loaded: rejected. It costs 0.7 GB all day to save under two seconds after a pause.
