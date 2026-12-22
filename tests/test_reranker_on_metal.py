"""The reranker on Apple's GPU: small, released when idle, same order (ADR 0017)."""
from __future__ import annotations

import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import inference_threads  # noqa: E402
import mlx_models  # noqa: E402
import reranker  # noqa: E402
import reranker_metal  # noqa: E402
import search_memory  # noqa: E402
from idle_release import IdleRelease  # noqa: E402

from tests.slow_machine import SHORT_TIMEOUT  # noqa: E402


def _wait_until(condition, seconds: float = 5.0) -> bool:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if condition():
            return True
        time.sleep(0.005)
    return False


@pytest.fixture
def metal(monkeypatch: pytest.MonkeyPatch):
    """A Mac whose loader is replaced: counts loads and releases."""
    seen = SimpleNamespace(loads=0, releases=0)

    class Model:
        def __init__(self, *_identity) -> None:
            seen.loads += 1

        def logits(self, pairs):
            return [float(len(passage)) for _, passage in pairs]

    def give_back() -> None:
        seen.releases += 1

    monkeypatch.delenv("LLMWIKI_RERANKER_MODEL", raising=False)
    monkeypatch.delenv("LLMWIKI_RERANKER_REVISION", raising=False)
    monkeypatch.delenv(reranker.PRECISION_ENV, raising=False)
    monkeypatch.setattr(reranker, "_have_reranker_deps", lambda: True)
    monkeypatch.setattr(reranker, "_reranker_bundle", None)
    monkeypatch.setattr(reranker, "_reranker_unavailable_reason", None)
    monkeypatch.setattr(mlx_models, "_chosen", False)
    monkeypatch.setattr(reranker_metal, "supported", lambda *_identity: True)
    monkeypatch.setattr(reranker_metal, "MetalCrossEncoder", Model)
    monkeypatch.setattr(reranker_metal, "give_memory_back", give_back)
    yield seen
    inference_threads.settle(5.0)


def _idle_after(monkeypatch: pytest.MonkeyPatch, seconds: float) -> None:
    monkeypatch.setattr(
        reranker,
        "_gpu_residency",
        IdleRelease(reranker._release_gpu_bundle, seconds, "test-idle-release"),
    )


def _documents(count: int) -> list[dict]:
    return [
        {"candidate_id": str(n), "summary": "x" * (n + 1), "rrf_score": 1.0 / (n + 1)}
        for n in range(count)
    ]


def test_metal_scores_twenty_passages_and_says_so(metal, monkeypatch) -> None:
    _idle_after(monkeypatch, 60.0)
    rows = reranker.rerank("question", _documents(25), limit=25)

    assert all(row["reranker_applied"] for row in rows)
    assert rows[0]["reranker_depth"] == reranker_metal.DEPTH == 20
    assert sum(row.get("rerank_score") is not None for row in rows) == 20


def test_an_explicit_depth_still_wins(metal, monkeypatch) -> None:
    _idle_after(monkeypatch, 60.0)
    assert reranker.rerank("question", _documents(9), depth=3)[0]["reranker_depth"] == 3


def test_a_quiet_reranker_leaves_memory_and_the_next_question_loads_it(
    metal, monkeypatch
) -> None:
    _idle_after(monkeypatch, 0.05)
    reranker.rerank("question", _documents(3))
    assert _wait_until(lambda: metal.releases == 1)
    assert reranker._reranker_bundle is None

    rows = reranker.rerank("question", _documents(3))
    assert rows[0]["reranker_applied"] is True
    assert metal.loads == 2
    assert _wait_until(lambda: metal.releases == 2)


def test_a_model_loaded_by_the_warm_up_is_released_too(metal, monkeypatch) -> None:
    _idle_after(monkeypatch, 0.05)
    assert reranker.reranker_available() is True
    assert _wait_until(lambda: metal.releases == 1)


def test_full_precision_by_name_stays_on_the_cpu(metal, monkeypatch) -> None:
    monkeypatch.setenv(reranker.PRECISION_ENV, "fp32")
    monkeypatch.setattr(reranker, "_cpu_bundle", lambda *_identity: {"precision": "fp32"})
    assert reranker._get_reranker_bundle() == {"precision": "fp32"}
    assert metal.loads == 0


def test_a_cpu_bundle_is_never_released(monkeypatch) -> None:
    watched: list[bool] = []
    monkeypatch.setattr(
        reranker, "_gpu_residency", SimpleNamespace(watch=lambda: watched.append(True))
    )
    reranker._release_when_idle({"precision": reranker.INT8_DYNAMIC})
    reranker._release_when_idle(None)
    assert watched == []


def test_nothing_is_released_while_it_is_in_use() -> None:
    released = threading.Event()
    held = IdleRelease(released.set, 0.03, "test-in-use")
    with held.in_use():
        held.watch()
        assert not released.wait(0.2)
    assert released.wait(SHORT_TIMEOUT)
    inference_threads.settle(5.0)


def test_one_thread_watches_however_often_it_is_asked() -> None:
    held = IdleRelease(lambda: None, 60.0, "test-one-watcher")
    for _ in range(5):
        held.watch()
    assert [t.name for t in inference_threads.running()].count("test-one-watcher") == 1
    inference_threads.settle(5.0)


def test_an_exiting_process_wakes_the_watcher_and_releases_nothing() -> None:
    released: list[bool] = []
    held = IdleRelease(lambda: released.append(True), 60.0, "test-exit")
    held.watch()
    started = time.monotonic()
    assert inference_threads.settle(5.0) == []
    assert time.monotonic() - started < 2.0
    assert released == []

    held.watch()
    assert "test-exit" in [t.name for t in inference_threads.running()]
    inference_threads.settle(5.0)


def test_only_the_two_product_defaults_share_a_tokenizer(monkeypatch) -> None:
    tokenizer = object()
    monkeypatch.setattr(
        search_memory, "_embedder_cache", SimpleNamespace(tokenizer=tokenizer)
    )
    default = (reranker.DEFAULT_RERANKER_MODEL, reranker.DEFAULT_RERANKER_REVISION)
    assert reranker._encoder_tokenizer(*default) is tokenizer
    assert reranker._encoder_tokenizer("org/other", "a" * 40) is None

    monkeypatch.setattr(search_memory, "_embedder_cache", None)
    assert reranker._encoder_tokenizer(*default) is None


def test_other_systems_do_not_ask_for_metal(monkeypatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    assert reranker_metal.supported("org/model", "a" * 40) is False


def test_padding_reaches_the_next_multiple_and_no_further() -> None:
    torch = pytest.importorskip("torch")
    if not hasattr(torch, "nn"):
        pytest.skip("a stand-in torch")
    for length, padded in ((1, 128), (128, 128), (129, 256), (512, 512)):
        rows = reranker_metal._padded(torch.ones(2, length, dtype=torch.long), 1)
        assert tuple(rows.shape) == (2, padded)


def _tiny_model_on_disk(folder: Path):
    """A two-layer cross-encoder of the supported architecture, and its answers."""
    import torch
    from transformers import XLMRobertaConfig, XLMRobertaForSequenceClassification

    torch.manual_seed(3)
    config = XLMRobertaConfig(
        vocab_size=50, hidden_size=16, num_hidden_layers=2, num_attention_heads=2,
        intermediate_size=32, max_position_embeddings=514, type_vocab_size=1,
        num_labels=1, pad_token_id=1,
    )
    model = XLMRobertaForSequenceClassification(config).eval()
    model.save_pretrained(folder)
    return model


class _ToyTokenizer:
    def __call__(self, queries, passages, **_options):
        import torch

        longest = max(len(q) + len(p) for q, p in zip(queries, passages))
        ids = torch.ones(len(queries), longest, dtype=torch.long)
        mask = torch.zeros_like(ids)
        for row, (query, passage) in enumerate(zip(queries, passages)):
            text = [3 + ord(letter) % 40 for letter in query + passage]
            ids[row, : len(text)] = torch.tensor(text)
            mask[row, : len(text)] = 1
        return {"input_ids": ids, "attention_mask": mask}


def test_the_small_loader_scores_like_the_ordinary_one(tmp_path, monkeypatch) -> None:
    torch = pytest.importorskip("torch")
    pytest.importorskip("transformers")
    if not reranker_metal._has_metal():
        pytest.skip("needs Apple's GPU")
    from transformers import AutoConfig

    ordinary = _tiny_model_on_disk(tmp_path)
    monkeypatch.setattr(reranker_metal, "_cached", lambda _m, _r, name: tmp_path / name)
    monkeypatch.setattr(
        reranker_metal, "_config", lambda *_identity: AutoConfig.from_pretrained(tmp_path)
    )
    pairs = [("what", "a short one"), ("what", "a passage that is rather longer")]
    model = reranker_metal.MetalCrossEncoder("m", "r", _ToyTokenizer)

    inputs = _ToyTokenizer()([q for q, _ in pairs], [p for _, p in pairs])
    with torch.inference_mode():
        expected = ordinary(**inputs).logits.reshape(-1).tolist()
    assert model.logits(pairs) == pytest.approx(expected, abs=2e-3)


def test_a_weights_file_missing_a_layer_is_refused(tmp_path, monkeypatch) -> None:
    pytest.importorskip("transformers")
    if not reranker_metal._has_metal():
        pytest.skip("needs Apple's GPU")
    from safetensors.torch import load_file, save_file
    from transformers import AutoConfig

    _tiny_model_on_disk(tmp_path)
    file = tmp_path / reranker_metal.WEIGHTS_FILE
    weights = load_file(file)
    weights.pop("classifier.dense.weight")
    save_file(weights, file, metadata={"format": "pt"})
    monkeypatch.setattr(reranker_metal, "_cached", lambda _m, _r, name: tmp_path / name)
    monkeypatch.setattr(
        reranker_metal, "_config", lambda *_identity: AutoConfig.from_pretrained(tmp_path)
    )
    with pytest.raises(ValueError, match="classifier.dense.weight"):
        reranker_metal.MetalCrossEncoder("m", "r", _ToyTokenizer)
