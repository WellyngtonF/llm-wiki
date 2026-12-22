"""The compile borrows the shared server's resident encoder (ADR 0016)."""
from __future__ import annotations

import asyncio
import http.server
import json
import sys
import threading
import types

import mcp_endpoint
import pytest
import search_memory

TOKEN = "test-token-value-not-a-real-secret"
MODEL = search_memory.EMBEDDING_MODEL
REVISION = search_memory.EMBEDDING_MODEL_REVISION


def _asked(**changes) -> dict:
    return {"model": MODEL, "revision": REVISION, "texts": ["uma pergunta"], **changes}


def _post(body: bytes, token: str = TOKEN):
    pytest.importorskip("mcp")
    pytest.importorskip("starlette")
    httpx = pytest.importorskip("httpx")
    import mcp_http

    app = mcp_http.build_app(token=TOKEN, host="127.0.0.1", port=8765)

    async def send():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport) as client:
            return await client.post(
                f"http://127.0.0.1:8765{mcp_endpoint.QUERY_VECTORS_PATH}",
                content=body,
                headers={"Authorization": f"Bearer {token}"},
            )

    return asyncio.run(send())


@pytest.fixture
def encoder(monkeypatch):
    asked: list[list[str]] = []

    def encode(texts):
        asked.append(list(texts))
        return [[0.25, -0.5] for _ in texts]

    monkeypatch.setattr(search_memory, "encode_queries", encode)
    return asked


def test_the_route_answers_with_one_vector_per_question(encoder):
    response = _post(json.dumps(_asked(texts=["a", "b"])).encode())

    assert response.status_code == 200
    assert response.json() == {"vectors": [[0.25, -0.5], [0.25, -0.5]]}
    assert encoder == [["a", "b"]]


def test_the_route_is_behind_the_token(encoder):
    assert _post(json.dumps(_asked()).encode(), token="wrong").status_code == 401
    assert encoder == []


@pytest.mark.parametrize(
    "body",
    [
        b"not json",
        b"[]",
        json.dumps(_asked(model="another/model")).encode(),
        json.dumps(_asked(revision="0" * 40)).encode(),
        json.dumps(_asked(texts=[])).encode(),
        json.dumps(_asked(texts=[1])).encode(),
        json.dumps(_asked(texts=["x"] * (mcp_endpoint.MAX_QUERY_TEXTS + 1))).encode(),
    ],
)
def test_a_request_this_server_cannot_answer_is_refused(encoder, body):
    assert _post(body).status_code == 400
    assert encoder == []


def test_an_oversized_request_is_refused_unread(encoder):
    body = b"x" * (mcp_endpoint.MAX_QUERY_VECTORS_BODY_BYTES + 1)
    assert _post(body).status_code == 413
    assert encoder == []


def test_a_server_without_a_model_says_so(monkeypatch):
    monkeypatch.setattr(search_memory, "encode_queries", lambda texts: [])
    assert _post(json.dumps(_asked()).encode()).status_code == 503


@pytest.fixture
def answering(tmp_path):
    """A loopback server that answers every request with what the test sets."""
    seen: list[tuple[str, dict]] = []
    answer = types.SimpleNamespace(status=200, body=b"{}")

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            raw = self.rfile.read(int(self.headers["Content-Length"]))
            seen.append((self.headers["Authorization"], json.loads(raw)))
            self.send_response(answer.status)
            self.send_header("Content-Length", str(len(answer.body)))
            self.end_headers()
            self.wfile.write(answer.body)

        def log_message(self, *_args):
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    token = tmp_path / "token"
    token.write_text(TOKEN, encoding="utf-8")

    def ask(texts):
        return mcp_endpoint.request_query_vectors(
            texts, MODEL, REVISION, port=server.server_address[1], token_path=token
        )

    yield types.SimpleNamespace(ask=ask, answer=answer, seen=seen)
    server.shutdown()
    server.server_close()


def test_the_client_returns_the_vectors_and_ignores_a_proxy(answering, monkeypatch):
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:9")
    monkeypatch.delenv("no_proxy", raising=False)
    answering.answer.body = json.dumps({"vectors": [[0.5, 1]]}).encode()

    assert answering.ask(["a"]) == [[0.5, 1]]
    assert answering.seen == [(f"Bearer {TOKEN}", _asked(texts=["a"]))]


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (404, b"{}"),
        (503, b"{}"),
        (200, b"not json"),
        (200, b"[]"),
        (200, b'{"vectors": []}'),
        (200, b'{"vectors": [[]]}'),
        (200, b'{"vectors": [[NaN]]}'),
        (200, b'{"vectors": [["1"]]}'),
        (200, b'{"vectors": [[1.0], [2.0]]}'),
    ],
)
def test_an_answer_that_is_not_the_vectors_is_no_answer(answering, status, body):
    answering.answer.status, answering.answer.body = status, body
    assert answering.ask(["a"]) is None


def test_no_token_and_no_server_are_no_answer(tmp_path):
    ask = mcp_endpoint.request_query_vectors
    assert ask(["a"], MODEL, REVISION, port=9, token_path=tmp_path / "absent") is None
    token = tmp_path / "token"
    token.write_text(TOKEN, encoding="utf-8")
    assert ask(["a"], MODEL, REVISION, port=9, token_path=token) is None


def test_the_shared_encoder_loads_no_model_while_the_server_answers(monkeypatch):
    monkeypatch.setattr(mcp_endpoint, "request_query_vectors", lambda *_args: [[1.0]])
    monkeypatch.setattr(search_memory, "_get_embedder", lambda: pytest.fail("loaded a model"))

    assert search_memory.shared_query_encoder()(["a"]) == [[1.0]]


def test_one_refusal_settles_it_and_the_model_answers_here(monkeypatch):
    asked = []
    monkeypatch.setattr(
        mcp_endpoint, "request_query_vectors", lambda *args: asked.append(args) or None
    )
    monkeypatch.setattr(
        search_memory, "_lazy_generation_query_encoder", lambda: lambda texts: [[2.0]]
    )
    encode = search_memory.shared_query_encoder()

    assert [encode(["a"]), encode(["b"])] == [[[2.0]], [[2.0]]]
    assert len(asked) == 1


@pytest.mark.parametrize(
    ("platform", "resident", "device"),
    [("darwin", True, "cpu"), ("darwin", False, None), ("linux", True, None)],
)
def test_only_a_resident_mac_server_keeps_the_encoder_off_the_gpu(
    monkeypatch, platform, resident, device
):
    loaded = []
    module = types.ModuleType("sentence_transformers")
    module.SentenceTransformer = lambda _model, **kwargs: loaded.append(kwargs) or object()
    monkeypatch.setitem(sys.modules, "sentence_transformers", module)
    monkeypatch.setattr(search_memory, "_embedder_cache", None)
    monkeypatch.setattr(search_memory, "_encoder_on_cpu", False)
    monkeypatch.setattr(search_memory.mlx_models, "loaded", lambda *_model: None)
    monkeypatch.setattr(search_memory.sys, "platform", platform)
    if resident:
        search_memory.keep_models_small()

    search_memory._get_embedder()

    assert loaded[0].get("device") == device


def test_the_contradiction_check_uses_the_encoder_it_is_given(monkeypatch) -> None:
    import contradiction_pipeline
    import search_memory

    asked: list[dict] = []
    monkeypatch.setattr(
        search_memory, "search", lambda _query, **options: asked.append(options) or []
    )
    encoder = object()
    contradiction_pipeline.default_secondary_search(
        search_memory.ROOT, "a claim", 5, encoder, False
    )
    contradiction_pipeline.default_secondary_search(search_memory.ROOT, "a claim", 5)

    assert asked[0]["generation_embedder"] is encoder
    assert asked[0]["generation_model_id"] == search_memory.EMBEDDING_MODEL
    assert asked[0]["rerank"] is False
    assert "generation_embedder" not in asked[1]
    assert asked[1]["rerank"] is True


def test_one_compile_run_holds_one_encoder(monkeypatch) -> None:
    import compile_memory

    made: list[object] = []
    monkeypatch.setattr(
        compile_memory, "_query_encoder", lambda: made.append(object()) or made[-1]
    )
    passed: list[tuple] = []
    monkeypatch.setattr(
        compile_memory, "default_secondary_search", lambda *args: passed.append(args) or []
    )
    monkeypatch.setattr(
        compile_memory, "SIMILAR_NOTE_SEARCH", compile_memory._SimilarNoteSearch()
    )
    for claim in ("one", "two"):
        compile_memory._contradiction_context(claim, 5)

    assert len(made) == 1
    assert {args[3] for args in passed} == {made[0]}
