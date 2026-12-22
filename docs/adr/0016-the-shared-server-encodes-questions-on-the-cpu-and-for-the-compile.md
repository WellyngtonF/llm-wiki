# The shared server encodes questions on the CPU, and for the compile too

Measured on 2026-12-22 on an Apple-silicon Mac, the shared MCP server (ADR 0008) held 1.8 GB. About 1.1 GB of that was the Metal driver's memory for one 118M-parameter encoder, and neither `torch.mps.empty_cache()` nor a heap release gave it back. At the same time every automatic compile started its own process, imported torch and loaded the same encoder on the GPU again, to turn a few daily entries into query vectors.

## Decision

- **The shared server keeps its encoder on the CPU on macOS** (`search_memory.keep_models_small`, called by `mcp_http.serve`; with MLX installed, ADR 0018 replaces this). It only encodes questions. Every other process keeps the default device, so the nightly still encodes passages in bulk on the GPU. Other platforms are unchanged.
- **The shared server also answers `POST /query-vectors`**, behind the same bearer token and the same Origin, Host and peer checks, and in the same worker slots as the tool calls. It takes a model name, its revision and up to 32 texts, and returns their query vectors. It reads nothing from the vault and writes nothing. A request for another model or revision is refused.
- **The compile asks that endpoint first** (`search_memory.shared_query_encoder`). No server, a server still warming, an older one, a busy one or a malformed answer all mean the same thing: the compile loads the model itself, as before. It asks once per run and does not retry after a refusal.

## Consequences

- Revises ADR 0008 and ADR 0013, which said the shared server answers MCP calls and nothing else. It now also answers this one request, from the vault's own compile. It is still not a scheduler, a queue worker or a watcher, and no MCP tool is added.
- The server's footprint falls from 1.8 GB to about 0.5 GB. A short question costs the same. A question near the 512-token limit takes 51-78 ms instead of 16-24 ms. The vectors agree to 7e-7.
- For thirteen questions, the similar-notes search of a compile falls from 3.6 s to 0.9 s of CPU and from 1.7 GB to 70 MB, with the same notes in the same order.
- The text of a daily entry now crosses a loopback socket. It goes only to the literal loopback address, with the token, and never through a proxy the environment names.
- A server that is up but still warming can hold a compile for up to 5 s, once.

## Considered Options

- An MCP tool that returns vectors: rejected. Every agent would carry its description in its context, and no agent needs it.
- Unload idle models: rejected for now. The first question after an idle period would pay the load again.
- Keep the encoder on the GPU and cap the driver's cache: rejected. The cached memory was not released by the documented call.
