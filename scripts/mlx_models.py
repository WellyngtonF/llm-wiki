"""The two pinned models on Apple's GPU through MLX, without PyTorch (ADR 0018).

PyTorch and the libraries over it take about 280 MB before any weight is read,
and this product only encodes texts and scores passages. The encoder loads here in
every process, the cross-encoder only in the shared server. Three things keep the
models small:

- the word table, most of both models, stays mapped from the weights file, and
  only the rows a text uses are read;
- the cross-encoder's layers are held at 8 bits, the text encoder's at 16;
- each tensor goes from the file to the GPU by itself, so loading never holds
  the whole model.

Only the product's two default models load here. Their tokenizer is one shared
SentencePiece file, and the splitting below was checked against theirs.
"""
from __future__ import annotations

import gc
import hashlib
import importlib.util
import json
import os
import platform
import struct
import sys
import threading
from collections import OrderedDict
from collections.abc import Callable, Sequence
from functools import partial
from pathlib import Path
from typing import Any

import model_cache

# As many candidates, and as much of each, as the other GPU path reads (ADR 0017).
from reranker_metal import DEPTH, MAX_TOKENS  # noqa: F401 - read as `engine.DEPTH`

PRECISION = "int8-mlx"
WEIGHTS_FILE = "model.safetensors"
TOKENIZER_FILE = "sentencepiece.bpe.model"
CONFIG_FILE = "config.json"
MODEL_FILES = (WEIGHTS_FILE, TOKENIZER_FILE, CONFIG_FILE)

QUANTIZED_BITS = 8
QUANTIZED_GROUP = 64
# Batches are padded to this multiple, so their buffers are reused.
PAD_MULTIPLE = 32
# What MLX may keep for reuse between questions. Unbounded, it keeps every size
# it has ever allocated.
BUFFER_CACHE_BYTES = 32 << 20
# MLX computes only when asked, and holds every intermediate until then. Asked
# every few layers, the reranker's peak falls from 832 to 444 MB; the numbers
# are the same. Each group is compiled, and the next is described while one
# still runs, which takes a tenth off the time.
LAYERS_AT_A_TIME = 3
# Texts encoded at once. Four at a time take two thirds of the time of one at a
# time; eight and more hold more memory and are no faster.
TEXTS_AT_A_TIME = 4
# Scores kept for batches already seen, as many as 32 questions send.
REMEMBERED_BATCHES = 320

START, PAD, END, UNKNOWN = 0, 1, 2, 3
# RoBERTa counts positions from the one after the padding token's; BERT from zero.
FIRST_POSITION = {"xlm-roberta": 2, "bert": 0}

# One model runs at a time: the GPU is one, and so is MLX's buffer cache.
_gpu = threading.Lock()
_chosen = False


def choose() -> None:
    """Called by the shared server; elsewhere the reranker keeps its own loaders."""
    global _chosen
    _chosen = True


def available() -> bool:
    """Whether this machine can run MLX and has it installed."""
    if sys.platform != "darwin" or platform.machine() != "arm64":
        return False
    return all(importlib.util.find_spec(name) for name in ("mlx", "sentencepiece", "numpy"))


def holds(model: str, revision: str) -> bool:
    """Whether the local cache has every file the loaders below read."""
    return all(model_cache.cached_file(model, revision, name) for name in MODEL_FILES)


def usable(model: str, revision: str) -> bool:
    """Whether that model can load here."""
    return available() and holds(model, revision)


def serves(model: str, revision: str) -> bool:
    """Whether this process should load the reranker here."""
    return _chosen and usable(model, revision)


def loaded(kind: Callable[[str, str], Any], model: str, revision: str) -> Any | None:
    """The model, or None where the caller should use PyTorch instead."""
    if not usable(model, revision):
        return None
    try:
        return kind(model, revision)
    except Exception as error:  # noqa: BLE001 - PyTorch still answers
        print(
            f"mlx_models: {model} did not load ({type(error).__name__}); using PyTorch",
            file=sys.stderr,
        )
        return None


def _required_file(model: str, revision: str, name: str) -> Path:
    path = model_cache.cached_file(model, revision, name)
    if path is None:
        raise FileNotFoundError(f"{model}@{revision[:12]} has no cached {name}")
    return path


class Tokenizer:
    """The token ids both models were trained on, without their markers."""

    def __init__(self, path: Path) -> None:
        import sentencepiece

        self._pieces = sentencepiece.SentencePieceProcessor(model_file=str(path))

    def ids(self, text: str) -> list[int]:
        # The models number every piece one higher than the file does, to make
        # room for the padding token. U+0085 is whitespace to them and not to
        # SentencePiece.
        pieces = self._pieces.encode(text.replace("\x85", " "))
        return [piece + 1 if piece else UNKNOWN for piece in pieces]


def single(ids: Sequence[int]) -> list[int]:
    """One text with its markers, cut to what the model reads."""
    return [START, *ids[: MAX_TOKENS - 2], END]


def pair(query: Sequence[int], passage: Sequence[int]) -> list[int]:
    """A question and a passage with their markers; the longer one is cut first."""
    room = MAX_TOKENS - 4
    kept_query, kept_passage = _shared_room(len(query), len(passage), room)
    return [START, *query[:kept_query], END, END, *passage[:kept_passage], END]


def _shared_room(first: int, second: int, room: int) -> tuple[int, int]:
    """How much of each fits when tokens leave the longer one, the second on a tie."""
    if first + second <= room:
        return first, second
    if first <= room // 2:
        return first, room - first
    if second <= room // 2:
        return room - second, second
    return room - room // 2, room // 2


class _Weights:
    """A safetensors file, read one tensor at a time through a map."""

    def __init__(self, path: Path) -> None:
        self._path = path
        with path.open("rb") as handle:
            size = struct.unpack("<Q", handle.read(8))[0]
            self._entries = json.loads(handle.read(size))
        self._start = 8 + size

    def mapped(self, name: str) -> Any:
        import numpy

        entry = self._entries.get(name)
        if entry is None:
            raise ValueError(f"weights missing for {name}")
        if entry["dtype"] != "F32":
            raise ValueError(f"{name} is {entry['dtype']}, not F32")
        return numpy.memmap(
            self._path,
            numpy.float32,
            "r",
            self._start + entry["data_offsets"][0],
            tuple(entry["shape"]),
        )

    def half(self, name: str) -> Any:
        import mlx.core as mx
        import numpy

        return mx.array(self.mapped(name).astype(numpy.float16))

    def quantized(self, name: str) -> tuple[Any, Any, Any]:
        import mlx.core as mx

        return tuple(mx.quantize(self.half(name), QUANTIZED_GROUP, QUANTIZED_BITS))


# What `quantized` returns, as the kept file names it.
QUANTIZED_PARTS = ("weight", "scales", "biases")


class _KeptWeights:
    """The same tensors as the GPU holds them, kept in one file after the first load.

    Quantizing reads 2.2 GB and takes most of a load. The word table is not
    kept: it stays mapped from the weights file.
    """

    def __init__(self, weights: _Weights, path: Path) -> None:
        self._weights = weights
        self._path = path
        self._kept = _read_kept(path)
        self._made: dict[str, Any] = {}
        self.mapped = weights.mapped

    def half(self, name: str) -> Any:
        return self._part(name, lambda: self._weights.half(name))

    def quantized(self, name: str) -> tuple[Any, Any, Any]:
        names = [f"{name}.{part}" for part in QUANTIZED_PARTS]
        if not all(part in self._kept for part in names):
            self._made.update(zip(names, self._weights.quantized(name)))
        return tuple(self._part(part, lambda: self._made[part]) for part in names)

    def _part(self, name: str, make: Callable[[], Any]) -> Any:
        if name in self._kept:
            return self._kept.pop(name)
        self._made[name] = make()
        return self._made[name]

    def keep(self) -> None:
        """Write the file if anything had to be made. It only saves time."""
        made, self._made, self._kept = self._made, {}, {}
        if not made:
            return
        try:
            _write_kept(self._path, made)
        except (OSError, RuntimeError) as error:
            print(f"mlx_models: {self._path.name} not kept ({error})", file=sys.stderr)


def _read_kept(path: Path) -> dict[str, Any]:
    import mlx.core as mx

    try:
        return dict(mx.load(str(path))) if path.is_file() else {}
    except (OSError, RuntimeError, ValueError):
        return {}


def _write_kept(path: Path, tensors: dict[str, Any]) -> None:
    """Whole or not at all, and the only one: a changed key replaces the old file."""
    import mlx.core as mx

    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    partial_file = path.with_name(f"{path.stem}.{os.getpid()}.partial{path.suffix}")
    try:
        mx.save_safetensors(str(partial_file), tensors)
        os.replace(partial_file, path)
    finally:
        partial_file.unlink(missing_ok=True)
    for other in path.parent.glob(f"*{path.suffix}"):
        if other != path:
            other.unlink(missing_ok=True)


def _kept_file(model: str, revision: str) -> Path:
    """Named after all that decides its bytes. A revision never changes its weights."""
    from memory_state import STATE_ROOT

    name = f"{model.replace('/', '--')}-{revision}-int{QUANTIZED_BITS}g{QUANTIZED_GROUP}"
    return Path(STATE_ROOT) / "cache" / "models" / "mlx" / f"{name}.safetensors"


_Source = _Weights | _KeptWeights


class _Linear:
    """One projection, at 8 bits or at 16."""

    def __init__(self, weights: _Source, name: str, *, quantized: bool) -> None:
        import mlx.core as mx

        weight = f"{name}.weight"
        self._weight = weights.quantized(weight) if quantized else (weights.half(weight),)
        self._bias = weights.half(f"{name}.bias")
        self._quantized = quantized
        mx.eval(*self._weight, self._bias)

    def __call__(self, rows: Any) -> Any:
        import mlx.core as mx

        if not self._quantized:
            return rows @ self._weight[0].T + self._bias
        weight, scales, biases = self._weight
        return self._bias + mx.quantized_matmul(
            rows,
            weight,
            scales=scales,
            biases=biases,
            transpose=True,
            group_size=QUANTIZED_GROUP,
            bits=QUANTIZED_BITS,
        )


class _Norm:
    def __init__(self, weights: _Source, name: str, epsilon: float) -> None:
        import mlx.core as mx

        self._weight = weights.half(f"{name}.weight")
        self._bias = weights.half(f"{name}.bias")
        self._epsilon = epsilon
        mx.eval(self._weight, self._bias)

    def __call__(self, rows: Any) -> Any:
        import mlx.core as mx

        return mx.fast.layer_norm(rows, self._weight, self._bias, self._epsilon)


class _Layer:
    """One block of the encoder: attention, then the feed-forward step."""

    def __init__(
        self, weights: _Source, name: str, heads: int, epsilon: float, *, quantized: bool
    ) -> None:
        def linear(part: str) -> _Linear:
            return _Linear(weights, f"{name}.{part}", quantized=quantized)

        self._heads = heads
        self._inputs = [linear(f"attention.self.{part}") for part in ("query", "key", "value")]
        self._attended = linear("attention.output.dense")
        self._attention_norm = _Norm(weights, f"{name}.attention.output.LayerNorm", epsilon)
        self._wide = linear("intermediate.dense")
        self._narrow = linear("output.dense")
        self._output_norm = _Norm(weights, f"{name}.output.LayerNorm", epsilon)

    def _split(self, rows: Any) -> Any:
        count, length, _ = rows.shape
        return rows.reshape(count, length, self._heads, -1).transpose(0, 2, 1, 3)

    def __call__(self, rows: Any, mask: Any) -> Any:
        import mlx.core as mx
        import mlx.nn as nn

        query, key, value = (self._split(linear(rows)) for linear in self._inputs)
        attended = mx.fast.scaled_dot_product_attention(
            query, key, value, scale=query.shape[-1] ** -0.5, mask=mask
        )
        attended = attended.transpose(0, 2, 1, 3).reshape(rows.shape)
        rows = self._attention_norm(rows + self._attended(attended))
        return self._output_norm(rows + self._narrow(nn.gelu(self._wide(rows))))


class _Encoder:
    """The transformer both models are: BERT and XLM-RoBERTa differ in one offset."""

    def __init__(self, weights: _Source, config: dict, prefix: str, *, quantized: bool) -> None:
        import mlx.core as mx

        if config["model_type"] not in FIRST_POSITION or config["hidden_act"] != "gelu":
            raise ValueError(f"unsupported model {config['model_type']}/{config['hidden_act']}")
        embeddings, epsilon = f"{prefix}embeddings", config["layer_norm_eps"]
        self._words = weights.mapped(f"{embeddings}.word_embeddings.weight")
        first = FIRST_POSITION[config["model_type"]]
        self._positions = (
            weights.half(f"{embeddings}.position_embeddings.weight")[first : first + MAX_TOKENS]
            + weights.half(f"{embeddings}.token_type_embeddings.weight")[0]
        )
        mx.eval(self._positions)
        self._norm = _Norm(weights, f"{embeddings}.LayerNorm", epsilon)
        self._layers = [
            _Layer(
                weights,
                f"{prefix}encoder.layer.{index}",
                config["num_attention_heads"],
                epsilon,
                quantized=quantized,
            )
            for index in range(config["num_hidden_layers"])
        ]
        self._groups = [
            mx.compile(partial(_through, self._layers[at : at + LAYERS_AT_A_TIME]))
            for at in range(0, len(self._layers), LAYERS_AT_A_TIME)
        ]

    def __call__(self, ids: Any) -> Any:
        import mlx.core as mx
        import numpy

        mask = mx.array(ids != PAD)[:, None, None, :]
        words = mx.array(self._words[ids].astype(numpy.float16))
        rows = self._norm(words + self._positions[: ids.shape[1]])
        for group in self._groups:
            before, rows = rows, group(rows, mask)
            mx.async_eval(rows)
            mx.eval(before)
        return rows


def _through(layers: Sequence[_Layer], rows: Any, mask: Any) -> Any:
    for layer in layers:
        rows = layer(rows, mask)
    return rows


def _padded(rows: list[list[int]]) -> Any:
    import numpy

    longest = max(len(row) for row in rows)
    padded = numpy.full((len(rows), longest + -longest % PAD_MULTIPLE), PAD, numpy.int64)
    for index, row in enumerate(rows):
        padded[index, : len(row)] = row
    return padded


def _opened(model: str, revision: str) -> tuple[Tokenizer, dict, _Weights]:
    import mlx.core as mx

    mx.set_cache_limit(BUFFER_CACHE_BYTES)
    config = json.loads(_required_file(model, revision, CONFIG_FILE).read_text(encoding="utf-8"))
    return (
        Tokenizer(_required_file(model, revision, TOKENIZER_FILE)),
        config,
        _Weights(_required_file(model, revision, WEIGHTS_FILE)),
    )


class TextEncoder:
    """The dual encoder, with the one method of `SentenceTransformer` this product calls."""

    def __init__(self, model: str, revision: str) -> None:
        self._tokenizer, config, weights = _opened(model, revision)
        with _gpu:
            self._encoder = _Encoder(weights, config, "", quantized=False)
        self._width = config["hidden_size"]

    def encode(self, texts: Sequence[str], **_presentation: object) -> Any:
        """One unit vector per text: the mean of its tokens, as the model was trained."""
        import numpy

        rows = [single(self._tokenizer.ids(text)) for text in texts]
        by_length = sorted(range(len(rows)), key=lambda index: len(rows[index]))
        vectors = numpy.empty((len(rows), self._width), numpy.float32)
        for start in range(0, len(rows), TEXTS_AT_A_TIME):
            batch = by_length[start : start + TEXTS_AT_A_TIME]
            vectors[batch] = self._vectors(_padded([rows[index] for index in batch]))
        return vectors

    def _vectors(self, ids: Any) -> Any:
        import mlx.core as mx
        import numpy

        with _gpu:
            read = mx.array(ids != PAD)[:, :, None]
            totals = (self._encoder(ids).astype(mx.float32) * read).sum(axis=1)
            return numpy.array(totals / mx.linalg.norm(totals, axis=1, keepdims=True))


class CrossEncoder:
    """The reranker. `logits` is its whole use."""

    def __init__(self, model: str, revision: str) -> None:
        self._tokenizer, config, original = _opened(model, revision)
        with _gpu:
            weights = _KeptWeights(original, _kept_file(model, revision))
            self._encoder = _Encoder(weights, config, "roberta.", quantized=True)
            self._dense = _Linear(weights, "classifier.dense", quantized=False)
            self._score = _Linear(weights, "classifier.out_proj", quantized=False)
            weights.keep()
        self._remembered: OrderedDict[tuple[int, bytes], list[float]] = OrderedDict()

    def logits(self, pairs: Sequence[tuple[str, str]]) -> list[float]:
        """One score per pair. A batch seen before is answered from memory.

        The same token ids give the same scores, and the scores go when the
        model does.
        """
        ids = _padded(
            [pair(self._tokenizer.ids(query), self._tokenizer.ids(text)) for query, text in pairs]
        )
        batch = (len(pairs), hashlib.sha256(ids.tobytes()).digest())
        with _gpu:
            known = self._remembered.get(batch)
            if known is None:
                known = self._remembered[batch] = self._scored(ids)
            self._remembered.move_to_end(batch)
            if len(self._remembered) > REMEMBERED_BATCHES:
                self._remembered.popitem(last=False)
            return list(known)

    def _scored(self, ids: Any) -> list[float]:
        import mlx.core as mx

        first = self._encoder(ids)[:, 0]
        scores = self._score(mx.tanh(self._dense(first))).astype(mx.float32)
        return scores.reshape(-1).tolist()


def give_memory_back() -> None:
    """Return a dropped model's memory to the system."""
    import mlx.core as mx

    gc.collect()
    with _gpu:
        mx.synchronize()
        mx.clear_cache()
