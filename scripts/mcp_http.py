"""One shared local MCP server over HTTP, for many agents at once (OPS-01).

Why this exists. Every agent on this machine starts its own stdio MCP
subprocess, and each one pays the same cold start: the semantic encoder alone
costs 7.99 s and ~1.1 GiB resident per process (`knowledge/log.md`,
2026-08-26). One resident server pays that once and every agent shares it.

What this is not. It is a *transport*, not a capability. The tool surface is
the same thirteen tools, reached through `mcp_server.build_server()` - the same
`_validate_tool_arguments`, the same operation deadline, the same envelope.
Nothing here dispatches a tool itself.

Protocol: Streamable HTTP as specified in MCP revision **2025-11-25**
(`https://modelcontextprotocol.io/specification/2025-11-25/basic/transports`),
which is the revision the installed SDK reports as
`mcp.types.LATEST_PROTOCOL_VERSION`. The framing is the SDK's
`StreamableHTTPSessionManager`; this module contributes the security boundary
around it.

The security boundary, and why each half is here (spec Security Warning,
verbatim): "Servers MUST validate the `Origin` header on all incoming
connections to prevent DNS rebinding attacks"; "When running locally, servers
SHOULD bind only to localhost (127.0.0.1) rather than all network interfaces
(0.0.0.0)"; "Servers SHOULD implement proper authentication for all
connections."

  1. Bind. Literal loopback only - `127.0.0.1` or `::1`. A hostname is
     refused, because a hostname is resolved and a resolver can be moved.
  2. Origin. **No** Origin header is ever accepted. A legitimate MCP client
     sends none; a browser always sends one on a cross-origin request. So
     "present" is sufficient to refuse, and the refusal is 403 as the spec
     requires. This is the hole that cost the Rust SDK CVE-2026-42559 (CVSS
     8.8) and the Ruby SDK CVE-2026-63118.
  3. Host. Must name the address we bound - 421 otherwise, matching the SDK's
     own `TransportSecurityMiddleware`, which also runs, inside the transport.
  4. Authentication. Loopback is not authentication: every process of every
     user on this machine can reach a loopback port. A bearer token, generated
     once and kept in a 0600 file, is what identifies a legitimate client. The
     token is never an argument, because on Linux `/proc/<pid>/cmdline` is
     world-readable - the mistake Jupyter's own security guidance names.

Run (explicit, opt-in; stdio stays the default and is unchanged):

    uv run --locked --no-sync python scripts/mcp_http.py --ensure

`--ensure` serves unless a server already holds the port, and then exits 0, so
a logon task and a by-hand start never make two. `--restart` asks a running
server to stop cleanly and starts it again; `--client-config` prints the entry
each agent registers. ADR 0008.

One process serves every agent, so the transport is stateless: no MCP session
lives in this process, nothing one client did shapes another client's call, and
a restart between two calls is invisible to the client. The tools hold no
per-session state - every call carries its own arguments and deadline.
"""
from __future__ import annotations

import argparse
import contextlib
import errno
import hmac
import json
import os
import secrets
import socket
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import mcp_endpoint  # noqa: E402
import mcp_server  # noqa: E402
from mcp_endpoint import (  # noqa: E402
    DEFAULT_HOST,
    DEFAULT_PORT,
    MCP_ENDPOINT_PATH,
    QUERY_VECTORS_PATH,
    SHUTDOWN_PATH,
)

# Literal addresses only. "localhost" is a name, and a name is resolved.
LITERAL_LOOPBACK_HOSTS = ("127.0.0.1", "::1")
LOOPBACK_PEERS = frozenset({"127.0.0.1", "::1", "::ffff:127.0.0.1"})
TOKEN_ENTROPY_BYTES = 32
TOKEN_FILE_MODE = 0o600
TOKEN_DIR_MODE = 0o700
BEARER_PREFIX = "bearer "
MAX_AUTHORIZATION_HEADER_BYTES = 4096


class HttpSurfaceError(RuntimeError):
    """The HTTP surface refuses to start or to serve a request."""


# ---------------------------------------------------------------------------
# Bind address
# ---------------------------------------------------------------------------


def require_loopback_host(host: str) -> str:
    """Return `host`, or refuse anything that is not literal loopback.

    `0.0.0.0` publishes a private vault to the network, so this fails closed
    rather than warning. A name (`localhost`) is refused too: it is resolved,
    and what resolves it is not ours to trust.
    """
    if host in LITERAL_LOOPBACK_HOSTS:
        return host
    allowed = " or ".join(LITERAL_LOOPBACK_HOSTS)
    raise HttpSurfaceError(
        f"refusing to bind {host!r}: the local MCP surface binds {allowed} only"
    )


def allowed_host_headers(host: str, port: int) -> tuple[str, ...]:
    """Host header values that name the address we actually bound."""
    return (
        f"127.0.0.1:{port}",
        f"localhost:{port}",
        f"[::1]:{port}",
        f"{host}:{port}",
    )


# ---------------------------------------------------------------------------
# Bearer token
# ---------------------------------------------------------------------------


def default_token_path() -> Path:
    """The token lives with the rest of the runtime state, under `run/`."""
    return mcp_endpoint.default_token_path()


def _private_mode_is_enforceable() -> bool:
    """Windows does not express 0600 in `st_mode`, so do not pretend to check."""
    return os.name == "posix"


def _require_private_mode(path: Path) -> None:
    if not _private_mode_is_enforceable():
        return
    mode = path.stat().st_mode & 0o777
    if mode & 0o077:
        raise HttpSurfaceError(
            f"token file {path} is reachable by other users (mode {mode:04o}); "
            "fix it with chmod 600 or delete it to mint a new token"
        )


def _read_existing_token(path: Path) -> str | None:
    """Reuse a token across restarts so agent configuration stays valid."""
    if not path.is_file():
        return None
    _require_private_mode(path)
    token = path.read_text(encoding="utf-8").strip()
    return token or None


def _write_new_token(path: Path) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(path.parent, TOKEN_DIR_MODE)
    token = secrets.token_urlsafe(TOKEN_ENTROPY_BYTES)
    temporary = path.with_name(f".{path.name}-{secrets.token_hex(8)}")
    _write_private_file(temporary, token + "\n")
    os.replace(temporary, path)
    with contextlib.suppress(OSError):
        os.chmod(path, TOKEN_FILE_MODE)
    return token


_NEW_PRIVATE_FILE_FLAGS = (
    os.O_WRONLY
    | os.O_CREAT
    | os.O_EXCL
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_BINARY", 0)
)


def _write_private_file(path: Path, text: str) -> None:
    """Create `path` anew with mode 0600; never open something already there.

    Audit 3, B6: the token used to be written with `O_TRUNC`, through any link
    that sat at its path. Research:
    `docs/research/2026-09-17-a-new-token-never-lands-in-someone-elses-file.md`.
    The descriptor and the stream above it are both untranslated, so the secret
    reaches disk as the characters it is on every platform. Research:
    `docs/research/2026-09-18-a-payload-is-written-as-the-bytes-it-is.md`.
    """
    descriptor = os.open(path, _NEW_PRIVATE_FILE_FLAGS, TOKEN_FILE_MODE)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
    except OSError:
        path.unlink(missing_ok=True)
        raise


def ensure_token(path: Path) -> str:
    """Return the shared secret, minting one on first run."""
    existing = _read_existing_token(path)
    if existing is not None:
        return existing
    return _write_new_token(path)


# ---------------------------------------------------------------------------
# Request guard
# ---------------------------------------------------------------------------


def _header_map(scope) -> dict[str, str]:
    headers: dict[str, str] = {}
    for raw_name, raw_value in scope.get("headers") or ():
        name = raw_name.decode("latin-1").lower()
        headers.setdefault(name, raw_value.decode("latin-1"))
    return headers


def _peer_host(scope) -> str | None:
    client = scope.get("client")
    if not client:
        return None
    return str(client[0])


def _refuse_peer(guard, scope, headers) -> tuple[int, str] | None:
    """Defence in depth behind the bind: judge the peer when we can see it."""
    peer = _peer_host(scope)
    if peer is None or peer in LOOPBACK_PEERS:
        return None
    return 403, "peer is not loopback"


def _refuse_host(guard, scope, headers) -> tuple[int, str] | None:
    host = headers.get("host")
    if host in guard.allowed_hosts:
        return None
    return 421, "invalid Host header"


def _refuse_origin(guard, scope, headers) -> tuple[int, str] | None:
    """Any Origin at all is a browser, and no browser is a legitimate client.

    Spec 2025-11-25: "If the `Origin` header is present and invalid, servers
    MUST respond with HTTP 403 Forbidden."  Here every present Origin is
    invalid, because this server serves no page that could produce one.
    """
    if "origin" not in headers:
        return None
    return 403, "Origin header is not accepted by the local MCP surface"


def _presented_token(headers) -> str | None:
    value = headers.get("authorization", "")
    if len(value) > MAX_AUTHORIZATION_HEADER_BYTES:
        return None
    if not value.lower().startswith(BEARER_PREFIX):
        return None
    return value[len(BEARER_PREFIX):].strip()


def _refuse_authorization(guard, scope, headers) -> tuple[int, str] | None:
    presented = _presented_token(headers)
    if presented is not None and hmac.compare_digest(presented, guard.token):
        return None
    return 401, "a valid bearer token is required"


_GUARD_CHECKS = (
    _refuse_peer,
    _refuse_host,
    _refuse_origin,
    _refuse_authorization,
)


async def _send_refusal(send, status: int, reason: str) -> None:
    body = f"{reason}\n".encode()
    headers = [
        (b"content-type", b"text/plain; charset=utf-8"),
        (b"content-length", str(len(body)).encode()),
    ]
    if status == 401:
        headers.append((b"www-authenticate", b'Bearer realm="llm-wiki"'))
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body})


class LoopbackGuard:
    """The only door. Everything the transport sees has passed all four checks."""

    def __init__(self, app, *, token: str, allowed_hosts) -> None:
        self.app = app
        self.token = token
        self.allowed_hosts = frozenset(allowed_hosts)

    def refusal(self, scope) -> tuple[int, str] | None:
        headers = _header_map(scope)
        for check in _GUARD_CHECKS:
            refusal = check(self, scope, headers)
            if refusal is not None:
                return refusal
        return None

    async def __call__(self, scope, receive, send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        refusal = self.refusal(scope)
        if refusal is None:
            await self.app(scope, receive, send)
            return
        await _send_refusal(send, refusal[0], refusal[1])


# ---------------------------------------------------------------------------
# Application
# ---------------------------------------------------------------------------


def _security_settings(host: str, port: int):
    """The SDK's own rebinding check, inside the transport, saying the same thing."""
    from mcp.server.transport_security import TransportSecuritySettings

    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=list(allowed_host_headers(host, port)),
        allowed_origins=[],
    )


def _session_manager(server, host: str, port: int, json_response: bool, stateless: bool):
    from mcp.server.streamable_http_manager import StreamableHTTPSessionManager

    return StreamableHTTPSessionManager(
        app=server,
        json_response=json_response,
        stateless=stateless,
        security_settings=_security_settings(host, port),
    )


class _StreamableEndpoint:
    """A callable object, not a function, so Starlette routes it as a raw ASGI app.

    A `Mount` would answer `/mcp` with a 307 to `/mcp/`, which every agent
    configuration would then have to know about; the endpoint path stays exact.
    """

    def __init__(self, manager) -> None:
        self.manager = manager

    async def __call__(self, scope, receive, send) -> None:
        await self.manager.handle_request(scope, receive, send)


def _shutdown_route(on_shutdown):
    """`POST /admin/shutdown`: stop after the calls in flight, behind the same guard.

    How the nightly pass brings a running server onto freshly updated code
    without killing a model mid-inference (`mcp_endpoint.restart_shared_server`).
    """
    from starlette.responses import PlainTextResponse
    from starlette.routing import Route

    async def shutdown(_request):
        on_shutdown()
        return PlainTextResponse("stopping\n", status_code=202)

    return Route(SHUTDOWN_PATH, shutdown, methods=["POST"])


def _asked_texts(raw: bytes) -> list[str] | None:
    """The questions of a well-formed request for the model this server holds."""
    import search_memory

    try:
        asked = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(asked, dict):
        return None
    if (asked.get("model"), asked.get("revision")) != (
        search_memory.EMBEDDING_MODEL,
        search_memory.EMBEDDING_MODEL_REVISION,
    ):
        return None
    texts = asked.get("texts")
    if not isinstance(texts, list) or not 1 <= len(texts) <= mcp_endpoint.MAX_QUERY_TEXTS:
        return None
    return texts if all(isinstance(text, str) for text in texts) else None


async def _bounded_body(request) -> bytes | None:
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > mcp_endpoint.MAX_QUERY_VECTORS_BODY_BYTES:
            return None
    return body


async def _encoded(texts: list[str]) -> list[list[float]]:
    """The vectors, or nothing when no worker or no model can give them in time."""
    import search_memory

    try:
        return await mcp_server._run_bounded(
            search_memory.encode_queries,
            texts,
            deadline=time.monotonic() + mcp_endpoint.QUERY_VECTORS_SECONDS,
        )
    except TimeoutError:  # a busy pool is one too
        return []


def _query_vectors_route():
    """`POST /query-vectors`: the resident encoder, for the vault's own compile.

    Behind the same guard and in the same worker slots as every tool call. It
    reads nothing from the vault and writes nothing. ADR 0016.
    """
    from starlette.responses import JSONResponse, PlainTextResponse
    from starlette.routing import Route

    async def query_vectors(request):
        body = await _bounded_body(request)
        if body is None:
            return PlainTextResponse("request too large\n", status_code=413)
        texts = _asked_texts(body)
        if texts is None:
            return PlainTextResponse("not a request this server can answer\n", status_code=400)
        vectors = await _encoded(texts)
        if not vectors:
            return PlainTextResponse("no vectors now\n", status_code=503)
        return JSONResponse({"vectors": vectors})

    return Route(QUERY_VECTORS_PATH, query_vectors, methods=["POST"])


def _mounted_app(manager, on_shutdown=None):
    from starlette.applications import Starlette
    from starlette.routing import Route

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        async with manager.run():
            yield

    routes = [
        Route(
            MCP_ENDPOINT_PATH,
            _StreamableEndpoint(manager),
            methods=["GET", "POST", "DELETE"],
        ),
        _query_vectors_route(),
    ]
    if on_shutdown is not None:
        routes.append(_shutdown_route(on_shutdown))
    return Starlette(routes=routes, lifespan=lifespan)


def build_app(
    *,
    token: str,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    json_response: bool = True,
    server=None,
    stateless: bool = True,
    on_shutdown=None,
):
    """Build the guarded ASGI application around one shared MCP server."""
    require_loopback_host(host)
    manager = _session_manager(
        server if server is not None else mcp_server.build_server(),
        host,
        port,
        json_response,
        stateless,
    )
    return LoopbackGuard(
        _mounted_app(manager, on_shutdown),
        token=token,
        allowed_hosts=allowed_host_headers(host, port),
    )


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def _require_mcp_available() -> None:
    if mcp_server.MCP_AVAILABLE:
        return
    raise HttpSurfaceError(
        "MCP package not installed. Run: uv sync --extra mcp-server"
    )


def _announce(host: str, port: int, token_path: Path) -> None:
    """Name the endpoint and where the secret is - never the secret itself."""
    print(f"llm-wiki MCP over HTTP: http://{host}:{port}{MCP_ENDPOINT_PATH}", file=sys.stderr)
    print(f"bearer token file: {token_path}", file=sys.stderr)
    if not _private_mode_is_enforceable():
        print(
            "warning: file permissions are not enforced on this platform; "
            "the token file is only as private as its directory",
            file=sys.stderr,
        )


def _close_navigation_sessions() -> None:
    try:
        mcp_server._close_navigation_session_manager(
            time.monotonic() + mcp_server.MCP_OPERATION_SECONDS
        )
    except Exception as error:  # noqa: BLE001 - reported, never hidden
        print(f"mcp_http: navigation sessions not closed cleanly: {error}", file=sys.stderr)


def _shutdown() -> None:
    """Close navigation, then let no model be mid-inference when we exit.

    Audit 3, A8: the stdio transport settled inference and this one did not,
    although abandoned retrieval stages run here. One rule, one function:
    `mcp_server._settle_inference`. Research:
    `docs/research/2026-09-17-the-shared-server-settles-inference-too.md`.
    """
    try:
        _close_navigation_sessions()
    finally:
        mcp_server._settle_inference()


# How long the warm-up may take before we give up and serve anyway. It is not a
# budget the warm-up is expected to use: measured 32.0-32.9 s on a four-core
# machine at load average 8-12. Three minutes is "something is wrong", not
# "this is slow".
_WARMUP_LIMIT_SECONDS = 180.0

# Every agent shares one pool here, where a stdio server had four slots for one
# agent. Eight on this 12-thread machine: a slot is a thread, mostly waiting on
# disk or a model, and one `mode=index` call may hold one for 600 s. Seven stdio
# servers used to run seven torch pools on the same cores at once, so eight
# slots in one process are still less contention than that. Bounded, so a typo
# cannot start a thousand threads.
SHARED_WORKER_SLOTS = 8
WORKER_SLOTS_ENV = "LLMWIKI_MCP_WORKER_SLOTS"
MAX_WORKER_SLOTS = 32


def shared_worker_slots() -> int:
    """The shared server's slot count: `LLMWIKI_MCP_WORKER_SLOTS`, else eight."""
    raw = os.environ.get(WORKER_SLOTS_ENV, "").strip()
    if not raw:
        return SHARED_WORKER_SLOTS
    try:
        value = int(raw)
    except ValueError:
        return SHARED_WORKER_SLOTS
    return min(max(value, 1), MAX_WORKER_SLOTS)


def _warm_shared_surface() -> None:
    """Load every retrieval dependency before the first agent can ask anything.

    This is the one thing a shared server can do that a per-agent stdio server
    cannot, and the reason is arithmetic rather than taste. The cost is paid
    once here instead of once per agent, so it stops being a per-question cost
    at all.

    Why it is synchronous, and why it is the whole path rather than the encoder
    alone. `mcp_server._start_encoder_warmup` already loads the encoder on a
    background thread for both transports. Measured here, interleaved, four
    fresh processes per variant on a four-core machine at load average 8-12,
    four paired `recall`/`get_decisions` rounds each:

        today, background encoder warm : 8 of 32 over the 10 s budget, p50 7.58 s
        this, synchronous full warm    : 0 of 32 over the budget,      p50 5.52 s

    Both halves matter. Background loading does not remove the work, it moves
    it alongside the first questions, and on a machine with four cores a 2 GiB
    model load competing with the mandatory retrieval legs is why a quarter of
    those calls still missed. And the encoder is not the only cold thing: the
    generation catalog validation, the FTS and graph handles, and the
    cross-encoder are each cold on the first call too.

    What it costs, measured on the same runs: 32.0-32.9 s before the port
    accepts anything, and 2275-2690 MiB resident. That is the honest price and
    it buys every later call. Set LLMWIKI_NO_SHARED_WARMUP=1 to skip it and
    serve immediately, which is the right choice on a memory-tight machine.

    A failure here is never fatal. Warming is an optimisation; if it cannot
    run, the server serves cold exactly as it does today.
    """
    if os.environ.get("LLMWIKI_NO_SHARED_WARMUP") == "1":
        # Still warm what a memory-tight machine can afford: the background
        # daemon load this function otherwise replaces. Without this the opt-out
        # would remove all warming rather than only the synchronous part.
        mcp_server._start_encoder_warmup()
        return
    print("warming the retrieval path before serving...", file=sys.stderr)
    started = time.monotonic()
    _run_warmup_query()
    _release_reranker_until_asked()
    print(
        f"warm after {time.monotonic() - started:.1f}s; now accepting requests",
        file=sys.stderr,
    )


def _release_reranker_until_asked() -> None:
    """The warm-up has recorded what reranking costs; until a question, nobody needs it."""
    import reranker

    reranker.release_until_asked()


def _run_warmup_query() -> None:
    """Throwaway questions down the real path, so nothing is warmed by proxy.

    One pass was not enough and the reason is not about this transport.
    `retrieval` admits an optional stage by comparing the cost the last
    finished run of that kind recorded against the window the caller can
    offer, and the pass that pays the one-time model load records that load —
    a figure clamped at the ceiling, meaning "never fits". Only a second,
    warm pass records the steady-state cost an admission decision can use.
    `mcp_server.warmup_retrieval_path` owns that, and owning it in one place
    is why this delegates instead of repeating the call.

    The earlier measurement here timed the answer rather than asking which
    legs reached it, which is how a single pass looked sufficient.
    """
    mcp_server.warmup_retrieval_path(_WARMUP_LIMIT_SECONDS)


_ADDRESS_IN_USE = frozenset({errno.EADDRINUSE, getattr(errno, "WSAEADDRINUSE", 10048)})


def bind_server_socket(host: str, port: int) -> socket.socket:
    """Take the port for this process alone, before any model is loaded.

    The bind is the single-instance guard: the operating system refuses a second
    holder, so a logon task and a by-hand start cannot both pay a 5 GB warm-up.
    On Windows a socket that sets SO_REUSEADDR may take over a bound port unless
    the holder set SO_EXCLUSIVEADDRUSE; POSIX keeps SO_REUSEADDR so a restart is
    not refused by connections still in TIME_WAIT.
    """
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    try:
        if os.name == "nt":
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, port))
        # Listening now lets a client that connects during the warm-up wait in
        # the backlog instead of being refused.
        sock.listen(128)
    except BaseException:
        sock.close()
        raise
    return sock


def _address_in_use(error: OSError) -> bool:
    return (
        error.errno in _ADDRESS_IN_USE
        or getattr(error, "winerror", None) in _ADDRESS_IN_USE
    )


def _bound_socket(host: str, port: int, ensure: bool) -> socket.socket | None:
    """The listening socket, or None when `ensure` finds a server already there."""
    try:
        return bind_server_socket(host, port)
    except OSError as error:
        if ensure and _address_in_use(error) and _held_by_llm_wiki(host, port):
            return None
        raise HttpSurfaceError(f"cannot bind {host}:{port}: {error}") from error


def _held_by_llm_wiki(host: str, port: int) -> bool:
    """Only our own server makes `--ensure` a no-op; another program is an error.

    On 2026-11-04 another agent's server held the old default port, and
    `--ensure` exited 0 as if the shared server were up.
    """
    identity = mcp_endpoint.holder_identity(host, port)
    if identity in {"llm_wiki", "llm_wiki_warming"}:
        return True
    print(f"port {host}:{port} is held by another program ({identity})", file=sys.stderr)
    return False


def serve(
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    token_path: Path | None = None,
    *,
    ensure: bool = False,
) -> int:
    """Serve the shared surface until interrupted or asked to stop."""
    import search_memory
    import uvicorn

    _require_mcp_available()
    host = require_loopback_host(host)
    path = Path(token_path) if token_path is not None else default_token_path()
    token = ensure_token(path)
    sock = _bound_socket(host, port, ensure)
    if sock is None:
        print(f"llm-wiki MCP is already serving on {host}:{port}", file=sys.stderr)
        return 0
    running: dict[str, object] = {}

    def stop() -> None:
        running["server"].should_exit = True

    search_memory.keep_models_small()
    app = build_app(token=token, host=host, port=port, on_shutdown=stop)
    _announce(host, port, path)
    try:
        # After the announce, so the operator can already see the endpoint and
        # the token file while this runs; before serving, because a warm-up
        # that races the first questions is the thing being fixed, not the fix.
        _warm_shared_surface()
        # Before serving, as the stdio transport does: the event loop must never
        # start a thread (`mcp_server.start_mcp_worker_pool`).
        mcp_server.MCP_WORKER_SLOTS = shared_worker_slots()
        mcp_server.start_mcp_worker_pool()
        config = uvicorn.Config(
            app, host=host, port=port, log_level="warning", access_log=False
        )
        server = uvicorn.Server(config)
        running["server"] = server
        server.run(sockets=[sock])
    finally:
        sock.close()
        _shutdown()
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Serve the LLM-Wiki MCP tools over local HTTP (opt-in; stdio stays the default)."
    )
    parser.add_argument("--host", default=DEFAULT_HOST, help="literal loopback address")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--token-file", default=None, help="where the bearer token lives")
    parser.add_argument(
        "--print-token",
        action="store_true",
        help="print the token to stdout and exit, without serving",
    )
    parser.add_argument(
        "--ensure",
        action="store_true",
        help="exit 0 without serving when a server already holds the port",
    )
    parser.add_argument(
        "--restart",
        action="store_true",
        help="stop a running server cleanly and start it again",
    )
    parser.add_argument(
        "--client-config",
        action="store_true",
        help="print the llm-wiki entry each agent registers, as JSON",
    )
    parser.add_argument(
        "--log-file",
        default=None,
        help="append the server's output here (default when run without a console)",
    )
    return parser


def _redirect_output(log_file: str | None) -> None:
    """Give a console-less server (`pythonw`, the logon task) somewhere to write.

    Without a console `sys.stderr` is None, and the warm-up report, uvicorn's
    errors and the shutdown notes would be lost.
    """
    if log_file is None and sys.stderr is not None:
        return
    path = Path(log_file) if log_file else mcp_endpoint.server_log_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    stream = open(path, "a", encoding="utf-8", buffering=1)  # noqa: SIM115 - process lifetime
    sys.stdout = sys.stderr = stream


def _restart(arguments) -> int:
    outcome = mcp_endpoint.restart_shared_server(
        require_loopback_host(arguments.host),
        arguments.port,
        Path(arguments.token_file) if arguments.token_file else None,
    )
    print(json.dumps(outcome))
    return 0 if outcome["status"] in {"restarted", "not_running"} else 1


def _print_client_config(arguments) -> int:
    host = require_loopback_host(arguments.host)
    print(json.dumps(mcp_endpoint.client_entries(host, arguments.port), indent=2))
    return 0


def _print_token(token_path: Path | None) -> int:
    path = Path(token_path) if token_path is not None else default_token_path()
    print(ensure_token(path))
    return 0


def main(argv=None) -> int:
    arguments = _parser().parse_args(argv)
    _redirect_output(arguments.log_file)
    try:
        if arguments.print_token:
            return _print_token(arguments.token_file)
        if arguments.client_config:
            return _print_client_config(arguments)
        if arguments.restart:
            return _restart(arguments)
        return serve(
            arguments.host, arguments.port, arguments.token_file, ensure=arguments.ensure
        )
    except HttpSurfaceError as error:
        print(str(error), file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
