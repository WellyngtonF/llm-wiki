"""The product's models through MLX: same answers, no PyTorch (ADR 0018)."""
from __future__ import annotations

import json
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

numpy = pytest.importorskip("numpy")

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import embedding_model  # noqa: E402
import inference_threads  # noqa: E402
import memory_state  # noqa: E402
import mlx_models  # noqa: E402
import reranker  # noqa: E402
import search_memory  # noqa: E402
from idle_release import IdleRelease  # noqa: E402

needs_mlx = pytest.mark.skipif(not mlx_models.available(), reason="needs MLX on Apple silicon")


@pytest.fixture
def shared_server(monkeypatch: pytest.MonkeyPatch):
    """A Mac with MLX whose loaders are stand-ins: records what loaded and released."""
    seen = SimpleNamespace(loaded=[], releases=0)

    class Encoder:
        def __init__(self, model, _revision) -> None:
            seen.loaded.append(model)

        def encode(self, texts, **_options):
            return numpy.ones((len(texts), 1))

    class CrossEncoder(Encoder):
        def logits(self, pairs):
            return [float(len(passage)) for _, passage in pairs]

    def released() -> None:
        seen.releases += 1

    for name in ("LLMWIKI_RERANKER_MODEL", "LLMWIKI_RERANKER_REVISION", reranker.PRECISION_ENV):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(mlx_models, "_chosen", False)
    monkeypatch.setattr(mlx_models, "available", lambda: True)
    monkeypatch.setattr(mlx_models, "holds", lambda *_identity: True)
    monkeypatch.setattr(mlx_models, "TextEncoder", Encoder)
    monkeypatch.setattr(mlx_models, "CrossEncoder", CrossEncoder)
    monkeypatch.setattr(mlx_models, "give_memory_back", released)
    monkeypatch.setattr(search_memory, "_encoder_on_cpu", False)
    monkeypatch.setattr(search_memory, "_embedder_cache", None)
    monkeypatch.setattr(reranker, "_reranker_bundle", None)
    monkeypatch.setattr(reranker, "_reranker_unavailable_reason", None)
    monkeypatch.setattr(
        reranker, "_gpu_residency", IdleRelease(reranker._release_gpu_bundle, 60.0, "test-mlx")
    )
    search_memory.keep_models_small()
    yield seen
    inference_threads.settle(5.0)


def _documents(count: int) -> list[dict]:
    return [
        {"candidate_id": str(n), "summary": "x" * (n + 1), "rrf_score": 1.0 / (n + 1)}
        for n in range(count)
    ]


def _no_pytorch(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("torch", "transformers", "sentence_transformers"):
        monkeypatch.setitem(sys.modules, name, None)


def test_the_shared_server_answers_without_pytorch(shared_server, monkeypatch) -> None:
    _no_pytorch(monkeypatch)

    assert search_memory.encode_queries(["question"]) == [[1.0]]
    rows = reranker.rerank("question", _documents(25), limit=25)

    assert shared_server.loaded == [embedding_model.EMBEDDING_MODEL, reranker.DEFAULT_RERANKER_MODEL]
    assert rows[0]["reranker_applied"] is True
    assert rows[0]["reranker_depth"] == mlx_models.DEPTH == 20


def test_another_process_keeps_its_reranker_and_encodes_passages_here(
    shared_server, monkeypatch
) -> None:
    monkeypatch.setattr(mlx_models, "_chosen", False)
    monkeypatch.setattr(reranker, "_have_reranker_deps", lambda: False)
    _no_pytorch(monkeypatch)

    assert reranker._get_reranker_bundle() is None
    assert search_memory._can_load_embedder() is True
    assert search_memory._lazy_passage_encoder()(["a page"]) == [[1.0]]
    assert shared_server.loaded == [embedding_model.EMBEDDING_MODEL]


@pytest.mark.parametrize(
    "environment",
    [
        {reranker.PRECISION_ENV: "fp32"},
        {"LLMWIKI_RERANKER_MODEL": "org/other", "LLMWIKI_RERANKER_REVISION": "a" * 40},
    ],
)
def test_what_the_operator_named_is_not_replaced(shared_server, monkeypatch, environment) -> None:
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(reranker, "_have_reranker_deps", lambda: True)
    monkeypatch.setattr(reranker.reranker_metal, "supported", lambda *_identity: False)
    monkeypatch.setattr(reranker, "_cpu_bundle", lambda *_identity: {"precision": "asked"})

    assert reranker._get_reranker_bundle() == {"precision": "asked"}
    assert shared_server.loaded == []


def test_a_model_mlx_cannot_load_falls_back_and_says_so(shared_server, monkeypatch, capsys) -> None:
    def broken(*_identity):
        raise ValueError("weights missing")

    monkeypatch.setattr(mlx_models, "CrossEncoder", broken)
    monkeypatch.setattr(reranker.reranker_metal, "supported", lambda *_identity: False)
    monkeypatch.setattr(reranker, "_cpu_bundle", lambda *_identity: {"precision": "cpu"})

    assert reranker._get_reranker_bundle() == {"precision": "cpu"}
    assert "using PyTorch" in capsys.readouterr().err


def test_the_reranker_leaves_after_the_warm_up_and_comes_back(shared_server) -> None:
    assert reranker.reranker_available() is True
    reranker.release_until_asked()

    assert reranker._reranker_bundle is None
    assert shared_server.releases == 1
    reranker.release_until_asked()
    assert shared_server.releases == 1
    assert reranker.rerank("question", _documents(3))[0]["reranker_applied"] is True


def test_a_model_in_use_is_not_released(shared_server) -> None:
    with reranker._resident_bundle() as bundle:
        reranker.release_until_asked()
        assert reranker._reranker_bundle is bundle
    assert shared_server.releases == 0


@pytest.mark.parametrize("platform, machine", [("linux", "aarch64"), ("darwin", "x86_64")])
def test_only_apple_silicon_asks_for_mlx(monkeypatch, platform, machine) -> None:
    monkeypatch.setattr(mlx_models.sys, "platform", platform)
    monkeypatch.setattr(mlx_models.platform, "machine", lambda: machine)
    monkeypatch.setattr(mlx_models.importlib.util, "find_spec", lambda _name: object())
    assert mlx_models.available() is False


def test_a_long_pair_loses_tokens_from_its_longer_side() -> None:
    def one_at_a_time(query: list[int], passage: list[int]) -> list[int]:
        while len(query) + len(passage) + 4 > mlx_models.MAX_TOKENS:
            (query if len(query) > len(passage) else passage).pop()
        return [0, *query, 2, 2, *passage, 2]

    sizes = (0, 1, 60, 253, 254, 255, 256, 400, 508, 509, 700)
    for first in sizes:
        for second in sizes:
            query, passage = list(range(10, 10 + first)), list(range(5000, 5000 + second))
            assert mlx_models.pair(query, passage) == one_at_a_time(query[:], passage[:])


def test_one_text_is_cut_to_what_the_model_reads() -> None:
    assert mlx_models.single([7, 8]) == [0, 7, 8, 2]
    assert len(mlx_models.single(range(3, 2000))) == mlx_models.MAX_TOKENS


def test_piece_numbers_become_token_numbers() -> None:
    tokenizer = mlx_models.Tokenizer.__new__(mlx_models.Tokenizer)
    tokenizer._pieces = SimpleNamespace(encode=lambda text: [0, 5] if text.strip() else [])
    assert tokenizer.ids("ab") == [mlx_models.UNKNOWN, 6]
    assert tokenizer.ids("ab\n") == [mlx_models.UNKNOWN, 6]
    assert tokenizer.ids("  ") == []


@needs_mlx
@pytest.mark.parametrize(
    "identity",
    [
        (embedding_model.EMBEDDING_MODEL, embedding_model.EMBEDDING_MODEL_REVISION),
        (reranker.DEFAULT_RERANKER_MODEL, reranker.DEFAULT_RERANKER_REVISION),
    ],
)
def test_a_text_becomes_the_tokens_its_model_was_trained_on(identity) -> None:
    """A passage ending in a newline had one token too many until 2026-12-22."""
    if not mlx_models.holds(*identity):
        pytest.skip("the pinned model is not in the local cache")
    transformers = pytest.importorskip("transformers")
    reference = transformers.AutoTokenizer.from_pretrained(
        identity[0], revision=identity[1], local_files_only=True
    )
    ours = mlx_models._opened(*identity)[0]
    texts = [
        "", " ", "a", "a ", "a\n", "  a \t\n\n", "a\x85", "a\x85b", "a\u00a0", "a\u3000b\r\n",
        "# Título\n\nUma linha.\n- outra, com `code()`\n", "日本語 and ﬁ x²\n",
    ]
    assert [ours.ids(text) for text in texts] == [
        reference(text, add_special_tokens=False)["input_ids"] for text in texts
    ]


def _written_model(folder: Path, model_type: str, prefix: str, drop: str | None = None) -> None:
    """A two-layer model with random weights, as safetensors holds one."""
    import struct


    config = {
        "model_type": model_type, "hidden_act": "gelu", "layer_norm_eps": 1e-5,
        "num_attention_heads": 2, "num_hidden_layers": 2, "hidden_size": 64,
    }
    width, wide = 64, 128
    shapes = {
        f"{prefix}embeddings.word_embeddings.weight": (50, width),
        f"{prefix}embeddings.position_embeddings.weight": (514, width),
        f"{prefix}embeddings.token_type_embeddings.weight": (1, width),
        "classifier.dense.weight": (width, width), "classifier.dense.bias": (width,),
        "classifier.out_proj.weight": (1, width), "classifier.out_proj.bias": (1,),
    }

    def dense(name: str, outputs: int, inputs: int) -> None:
        shapes[f"{name}.weight"], shapes[f"{name}.bias"] = (outputs, inputs), (outputs,)

    def norm(name: str) -> None:
        shapes[f"{name}.weight"] = shapes[f"{name}.bias"] = (width,)

    norm(f"{prefix}embeddings.LayerNorm")
    for index in range(2):
        layer = f"{prefix}encoder.layer.{index}"
        for part in ("self.query", "self.key", "self.value", "output.dense"):
            dense(f"{layer}.attention.{part}", width, width)
        dense(f"{layer}.intermediate.dense", wide, width)
        dense(f"{layer}.output.dense", width, wide)
        norm(f"{layer}.attention.output.LayerNorm")
        norm(f"{layer}.output.LayerNorm")
    shapes.pop(drop, None)
    random = numpy.random.default_rng(3)
    header, blobs, offset = {}, [], 0
    for name, shape in shapes.items():
        blob = (random.normal(size=shape) * 0.2).astype(numpy.float32).tobytes()
        header[name] = {
            "dtype": "F32", "shape": shape, "data_offsets": [offset, offset + len(blob)],
        }
        blobs.append(blob)
        offset += len(blob)
    text = json.dumps(header).encode()
    (folder / mlx_models.WEIGHTS_FILE).write_bytes(
        struct.pack("<Q", len(text)) + text + b"".join(blobs)
    )
    (folder / mlx_models.CONFIG_FILE).write_text(json.dumps(config))


class _ToyTokenizer:
    def __init__(self, _path) -> None:
        pass

    def ids(self, text: str) -> list[int]:
        return [3 + ord(letter) % 40 for letter in text]


@pytest.fixture
def toy(tmp_path, monkeypatch):
    monkeypatch.setattr(mlx_models, "Tokenizer", _ToyTokenizer)
    monkeypatch.setattr(mlx_models, "_required_file", lambda _m, _r, name: tmp_path / name)
    monkeypatch.setattr(memory_state, "STATE_ROOT", tmp_path / "state")
    return tmp_path


@needs_mlx
def test_a_passage_scores_the_same_alone_and_beside_a_longer_one(toy) -> None:
    _written_model(toy, "xlm-roberta", "roberta.")
    model = mlx_models.CrossEncoder("m", "r")
    short, long = ("what", "a short one"), ("what", "a passage that is rather longer " * 4)

    together = model.logits([short, long])

    assert together == pytest.approx([model.logits([short])[0], model.logits([long])[0]], abs=2e-2)
    assert together[0] != pytest.approx(together[1], abs=1e-3)


@needs_mlx
def test_the_models_answer_the_same_from_any_thread(toy) -> None:
    _written_model(toy, "xlm-roberta", "roberta.")
    held: list = []
    loader = threading.Thread(target=lambda: held.append(mlx_models.CrossEncoder("m", "r")))
    loader.start()
    loader.join()
    expected = held[0].logits([("a", "b c d")])
    answers: list = []
    threads = [
        threading.Thread(target=lambda: answers.append(held[0].logits([("a", "b c d")])))
        for _ in range(4)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert answers == [expected] * 4


@needs_mlx
def test_a_text_has_one_unit_vector_whatever_it_is_encoded_with(toy) -> None:
    _written_model(toy, "bert", "")
    encoder = mlx_models.TextEncoder("m", "r")
    texts = ["a long text " * 9, "one", "another question", "", "a line\n" * 5, "two"]

    together = encoder.encode(texts)

    assert numpy.linalg.norm(together, axis=1) == pytest.approx([1.0] * 6, abs=1e-5)
    alone = numpy.vstack([encoder.encode([text]) for text in texts])
    assert numpy.abs(together - alone).max() < 5e-3
    assert encoder.encode([]).shape == (0, 64)


@needs_mlx
def test_a_weights_file_missing_a_layer_is_refused(toy) -> None:
    missing = "roberta.encoder.layer.1.output.dense.weight"
    _written_model(toy, "xlm-roberta", "roberta.", drop=missing)
    with pytest.raises(ValueError, match=missing):
        mlx_models.CrossEncoder("m", "r")


def _kept(toy: Path) -> list[Path]:
    return sorted((toy / "state/cache/models/mlx").iterdir())


@needs_mlx
def test_the_second_load_reads_the_quantized_weights_kept_by_the_first(toy, monkeypatch) -> None:
    _written_model(toy, "xlm-roberta", "roberta.")
    pairs = [("what", "a short one"), ("what", "a longer passage")]
    expected = mlx_models.CrossEncoder("m", "r").logits(pairs)
    kept = _kept(toy)

    def not_again(*_arguments):
        raise AssertionError("read from the original weights")

    monkeypatch.setattr(mlx_models._Weights, "half", not_again)
    assert mlx_models.CrossEncoder("m", "r").logits(pairs) == expected
    assert _kept(toy) == kept and len(kept) == 1


@needs_mlx
def test_another_revision_replaces_the_kept_file(toy) -> None:
    _written_model(toy, "xlm-roberta", "roberta.")
    mlx_models.CrossEncoder("m", "r")
    mlx_models.CrossEncoder("m", "s")
    assert [path.name for path in _kept(toy)] == ["m-s-int8g64.safetensors"]


@needs_mlx
def test_a_broken_kept_file_is_made_again(toy) -> None:
    _written_model(toy, "xlm-roberta", "roberta.")
    pairs = [("a", "b c d")]
    expected = mlx_models.CrossEncoder("m", "r").logits(pairs)
    (kept,) = _kept(toy)
    whole = kept.read_bytes()
    kept.write_bytes(whole[: len(whole) // 2])

    assert mlx_models.CrossEncoder("m", "r").logits(pairs) == expected
    assert kept.read_bytes() == whole


@needs_mlx
def test_a_cache_that_cannot_be_written_costs_only_time(toy, capsys) -> None:
    _written_model(toy, "xlm-roberta", "roberta.")
    (toy / "state").write_text("not a directory")
    assert mlx_models.CrossEncoder("m", "r").logits([("a", "b")])
    assert "not kept" in capsys.readouterr().err


@needs_mlx
def test_the_real_encoder_agrees_with_pytorch() -> None:
    """In a process each: the two libraries never share one here either."""
    identity = (embedding_model.EMBEDDING_MODEL, embedding_model.EMBEDDING_MODEL_REVISION)
    if not mlx_models.holds(*identity):
        pytest.skip("the pinned encoder is not in the local cache")
    pytest.importorskip("sentence_transformers")
    texts = ["query: como o índice é refeito?", "query: 日本語 and a trailing space ", "query: x"]
    small = mlx_models.TextEncoder(*identity).encode(texts)
    program = (
        "import json, sys; from sentence_transformers import SentenceTransformer as S;"
        "m = S(sys.argv[1], revision=sys.argv[2], local_files_only=True, device='cpu');"
        "print(json.dumps(m.encode(json.loads(sys.argv[3])).tolist()))"
    )
    answered = subprocess.run(
        [sys.executable, "-c", program, *identity, json.dumps(texts)],
        check=True, capture_output=True, text=True,
    )
    expected = json.loads(answered.stdout.splitlines()[-1])
    for one, other in zip(small, expected):
        assert one == pytest.approx(numpy.array(other) / numpy.linalg.norm(other), abs=5e-4)


@needs_mlx
def test_a_batch_seen_before_is_not_computed_again(toy, monkeypatch) -> None:
    monkeypatch.setattr(mlx_models, "REMEMBERED_BATCHES", 2)
    _written_model(toy, "xlm-roberta", "roberta.")
    model = mlx_models.CrossEncoder("m", "r")
    computed = []
    scored = model._scored
    monkeypatch.setattr(model, "_scored", lambda ids: computed.append(1) or scored(ids))
    pairs = [("a", "b c d"), ("a", "another one")]

    first = model.logits(pairs)
    first.append(0.0)
    assert model.logits(pairs) == first[:-1]
    assert len(computed) == 1
    assert model.logits(pairs[::-1]) == pytest.approx(first[1::-1], abs=2e-2)
    model.logits([("a", "third")])
    assert len(computed) == 3 and len(model._remembered) == 2
    model.logits(pairs)
    assert len(computed) == 4, "the oldest batch was let go"
