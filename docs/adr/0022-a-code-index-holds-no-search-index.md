# A code index holds no search index

A generation of a repository's code carried the same three artifacts as a generation of memory: the source manifest, the Evidence Graph and an FTS index. Search reads only the generation the active pointer names, and that is always memory. Code questions read the Evidence Graph. So each build wrote and validated an FTS index that nothing opened: 24 MB of 301 MB and 0.4 s of 11.3 s of CPU for the scripts and tests of this repository.

## Decision

- **A code generation is registered without `search.sqlite3`.** The manifest names its `code_roots`, and those must match the roots in its own source manifest. A memory generation without the file is still refused.
- **Such a generation can never be activated or chosen as the fallback for search.**

## Consequences

- Code generations written before this stay valid and leave by retention.
- An older release refuses the new ones. After a rollback, index each repository again.
- Text search inside code, if it is ever wanted, needs a new decision.

## Considered Options

- Build the index on first use: nothing uses it.
- Keep it for symmetry: it costs disk and time in every build, and no reader opens it.
