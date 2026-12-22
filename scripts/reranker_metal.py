"""The cross-encoder on Apple's GPU, in the memory a desktop can spare (ADR 0017).

Int8 dynamic quantisation, the CPU's precision, does not run on macOS. Half
precision on Metal does, but loaded the ordinary way it takes the process up to
2.4 GB. Three things hold it to about 0.75 GB, with the same order of results:

- the word table, 256M of the model's 568M parameters, stays mapped from the
  weights file, and only the rows a passage uses are read;
- passages are padded to a multiple of 128 tokens, because Metal compiles one
  graph per input shape and never evicts it;
- the question encoder's tokenizer is reused when it is already loaded.
"""
from __future__ import annotations

import gc
import sys
from pathlib import Path
from typing import Any

PRECISION = "fp16-metal"
# Twenty passages take about 0.7 s here. Of 86 Portuguese questions over English
# notes, the right note came first for 31 at this depth.
DEPTH = 20
MAX_TOKENS = 512
PAD_MULTIPLE = 128
ARCHITECTURE = "xlm-roberta"
WEIGHTS_FILE = "model.safetensors"
WORD_TABLE = "roberta.embeddings.word_embeddings.weight"
# RoBERTa counts positions from the one after the padding token's.
FIRST_POSITION = 2


def _has_metal() -> bool:
    if sys.platform != "darwin":
        return False
    import torch

    mps = getattr(getattr(torch, "backends", None), "mps", None)
    return mps is not None and bool(mps.is_available())


def _cached(model: str, revision: str, name: str) -> Path | None:
    from huggingface_hub import try_to_load_from_cache

    found = try_to_load_from_cache(model, name, revision=revision)
    return Path(found) if isinstance(found, str) else None


def supported(model: str, revision: str) -> bool:
    """Whether this machine and this model fit the loader below."""
    if not _has_metal():
        return False
    if _cached(model, revision, WEIGHTS_FILE) is None:
        return False
    return _config(model, revision).model_type == ARCHITECTURE


def _config(model: str, revision: str) -> Any:
    from transformers import AutoConfig

    return AutoConfig.from_pretrained(
        model, revision=revision, local_files_only=True, trust_remote_code=False
    )


class MetalCrossEncoder:
    """One loaded cross-encoder. `logits` is its whole use."""

    def __init__(self, model: str, revision: str, shared_tokenizer: Any) -> None:
        self._identity = (model, revision)
        self._shared_tokenizer = shared_tokenizer
        self._tokenizer: Any | None = None
        self._encoder, self._word_table = _load(model, revision)

    def logits(self, pairs: list[tuple[str, str]]) -> list[float]:
        import torch

        batch = self._encoded(pairs)
        with torch.inference_mode():
            return self._encoder(**batch).logits.float().reshape(-1).tolist()

    def _resolved_tokenizer(self) -> Any:
        # At the first question, not at the load: a warm-up loads this model
        # before the encoder whose tokenizer it would reuse.
        if self._tokenizer is None:
            self._tokenizer = self._shared_tokenizer() or _own_tokenizer(*self._identity)
        return self._tokenizer

    def _encoded(self, pairs: list[tuple[str, str]]) -> dict[str, Any]:
        """The inputs on the GPU, with the word rows already looked up.

        The tokenizer keeps its padding and truncation as state, and the encoder
        may be using it on another thread. These are the encoder's own settings,
        so nothing changes under it; the extra padding is added afterwards.
        """
        import torch

        encoded = self._resolved_tokenizer()(
            [query for query, _ in pairs],
            [passage for _, passage in pairs],
            padding=True,
            truncation="longest_first",
            max_length=MAX_TOKENS,
            return_tensors="pt",
        )
        ids, mask = _padded(encoded["input_ids"], 1), _padded(encoded["attention_mask"], 0)
        positions = torch.arange(ids.shape[1]) + FIRST_POSITION
        inputs = {
            "inputs_embeds": self._word_table[ids].to(torch.float16),
            "attention_mask": mask,
            "position_ids": positions.expand(ids.shape),
            "token_type_ids": torch.zeros_like(ids),
        }
        return {name: value.to("mps") for name, value in inputs.items()}


def _padded(rows: Any, value: int) -> Any:
    import torch

    missing = -rows.shape[1] % PAD_MULTIPLE
    return torch.nn.functional.pad(rows, (0, missing), value=value)


def _own_tokenizer(model: str, revision: str) -> Any:
    from transformers import AutoTokenizer

    return AutoTokenizer.from_pretrained(
        model, revision=revision, local_files_only=True, trust_remote_code=False
    )


def _load(model: str, revision: str) -> tuple[Any, Any]:
    """The encoder on the GPU in half precision, and the word table in its file.

    Each tensor goes from the file to the GPU by itself. `from_pretrained` first
    builds the whole model in memory, and that copy is not given back.
    """
    import torch
    from safetensors import safe_open
    from transformers import AutoModelForSequenceClassification

    config = _config(model, revision)
    with torch.device("meta"):
        encoder = AutoModelForSequenceClassification.from_config(config)
    # Never read, since `inputs_embeds` replaces it; a meta tensor would not move.
    encoder.roberta.embeddings.word_embeddings = torch.nn.Embedding(1, 1)
    weights = safe_open(str(_cached(model, revision, WEIGHTS_FILE)), "pt")
    wanted = set(encoder.state_dict()) - {WORD_TABLE}
    state = {
        name: weights.get_tensor(name).to(torch.float16).to("mps")
        for name in weights.keys()
        if name in wanted
    }
    if set(state) != wanted:
        raise ValueError(f"weights missing for {sorted(wanted - set(state))[:3]}")
    encoder.load_state_dict(state, strict=False, assign=True)
    return encoder.eval(), weights.get_tensor(WORD_TABLE)


def give_memory_back() -> None:
    """Return a dropped model's memory to the system.

    Without the wait, the driver still counts the last buffers as in use and
    `empty_cache` keeps them.
    """
    import torch

    gc.collect()
    torch.mps.synchronize()
    torch.mps.empty_cache()
