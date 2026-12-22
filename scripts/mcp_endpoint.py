"""Where the shared MCP server listens, and how to stop or restart it.

Standard library only, so the nightly pass and the installer checks can use it
without importing the server, its SDK or a model. `mcp_http` serves; this
module only names the endpoint and talks to it. ADR 0008.
"""
from __future__ import annotations

import http.client
import json
import math
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

DEFAULT_HOST = "127.0.0.1"
# Not 8765: that port is a common default for local dev servers, and on the
# owner's machine another agent already held it (2026-11-04). Below Windows'
# dynamic range (49152+), so the system never hands it out to a client socket.
DEFAULT_PORT = 47615
MCP_ENDPOINT_PATH = "/mcp"
SHUTDOWN_PATH = "/admin/shutdown"
QUERY_VECTORS_PATH = "/query-vectors"
MAX_QUERY_TEXTS = 32
MAX_QUERY_VECTORS_BODY_BYTES = 256 * 1024
MAX_QUERY_VECTORS_ANSWER_BYTES = 4 * 1024 * 1024
QUERY_VECTORS_SECONDS = 5.0
# On Windows the clients read the bearer token from this user environment
# variable, which every process inherits. On macOS an app started from the Dock
# or by T3 Code never sees a shell profile export, so there Claude reads the
# token file through a header helper and Codex and Antigravity carry the token
# in their private config (ADR 0015).
TOKEN_ENV = "LLMWIKI_MCP_TOKEN"
# How each client spells "the bearer token from TOKEN_ENV" in its own config.
CLAUDE_AUTHORIZATION = f"Bearer ${{{TOKEN_ENV}}}"
OPENCODE_AUTHORIZATION = f"Bearer {{env:{TOKEN_ENV}}}"
TASK_NAME = "LLMWiki-McpHttp"
# The macOS LaunchAgent that plays the logon task's part (ADR 0013).
LAUNCHD_LABEL = "io.github.ekgardt.llm-wiki.mcp-http"
# A stopping server finishes the calls it has, then settles inference for up to
# `mcp_server.SHUTDOWN_INFERENCE_SECONDS` (30 s). The port closes before that.
STOP_WAIT_SECONDS = 60.0
REQUEST_SECONDS = 10.0


def endpoint_url(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT) -> str:
    shown = f"[{host}]" if ":" in host else host
    return f"http://{shown}:{port}{MCP_ENDPOINT_PATH}"


def is_shared_url(url: object) -> bool:
    """True for the shared server's URL on a literal loopback address."""
    if not isinstance(url, str):
        return False
    for host in ("127.0.0.1", "[::1]"):
        prefix = f"http://{host}:"
        if url.startswith(prefix) and url.endswith(MCP_ENDPOINT_PATH):
            port = url[len(prefix):-len(MCP_ENDPOINT_PATH)]
            return port.isdigit() and 0 < int(port) < 65536
    return False


def default_token_path() -> Path:
    """The token lives with the rest of the runtime state, under `run/`."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from memory_state import STATE_DIR

    return Path(STATE_DIR) / "mcp-http" / "token"


def claude_headers_helper(token_path: Path) -> str:
    """A shell command that prints Claude Code's request headers from the token file.

    Claude Code runs it at every connection, so the token never sits in
    `~/.claude.json` and no environment variable has to reach the app.
    """
    import shlex

    quoted = shlex.quote(str(token_path))
    return f"printf '{{\"Authorization\": \"Bearer %s\"}}' \"$(tr -d '[:space:]' < {quoted})\""


def bearer_headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def is_bearer_headers(headers: object) -> bool:
    """True for exactly one non-empty `Authorization: Bearer <token>` header."""
    if not isinstance(headers, dict) or set(headers) != {"Authorization"}:
        return False
    value = headers["Authorization"]
    return isinstance(value, str) and value.startswith("Bearer ") and bool(value[7:].strip())


def client_entries(
    host: str = DEFAULT_HOST, port: int = DEFAULT_PORT, token_path: Path | None = None
) -> dict:
    """The `llm-wiki` entry each client registers to reach the shared server.

    None of them holds the token: see `token_entries` for the clients that can
    only carry it in their config.
    """
    url = endpoint_url(host, port)
    if os.name == "nt":
        claude = {"type": "http", "url": url, "headers": {"Authorization": CLAUDE_AUTHORIZATION}}
    else:
        path = token_path if token_path is not None else default_token_path()
        claude = {"type": "http", "url": url, "headersHelper": claude_headers_helper(Path(path))}
    return {
        "claude": claude,
        "codex": {"url": url, "bearer_token_env_var": TOKEN_ENV},
        "opencode": {
            "type": "remote",
            "url": url,
            "headers": {"Authorization": OPENCODE_AUTHORIZATION},
            "enabled": True,
        },
    }


def token_entries(token: str, host: str = DEFAULT_HOST, port: int = DEFAULT_PORT) -> dict:
    """Entries for the clients with no header helper: the token sits in their config.

    Codex and Antigravity read neither a command nor a file for a header, and on
    macOS no environment variable reaches them (ADR 0015). Their config files
    are private to the user; the installer keeps them so.
    """
    url = endpoint_url(host, port)
    return {
        "codex": {"url": url, "http_headers": bearer_headers(token)},
        "antigravity": {"serverUrl": url, "headers": bearer_headers(token)},
    }


def read_token(token_path: Path | None = None) -> str | None:
    """The shared server's token, or None when it has not been minted yet."""
    return _read_token(Path(token_path) if token_path is not None else default_token_path())


def _read_token(token_path: Path) -> str | None:
    try:
        token = token_path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return token or None


def request_shutdown(
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    token_path: Path | None = None,
) -> str:
    """Ask a running server to stop cleanly: `stopping`, `not_running` or a refusal."""
    path = token_path if token_path is not None else default_token_path()
    token = _read_token(Path(path))
    if token is None:
        return "not_running" if not is_listening(host, port) else "no_token"
    shown = f"[{host}]" if ":" in host else host
    request = urllib.request.Request(
        f"http://{shown}:{port}{SHUTDOWN_PATH}",
        data=b"",
        method="POST",
        headers={"Authorization": f"Bearer {token}"},
    )
    try:
        with urllib.request.urlopen(request, timeout=REQUEST_SECONDS) as response:
            return "stopping" if response.status == 202 else f"refused_{response.status}"
    except urllib.error.HTTPError as error:
        return f"refused_{error.code}"
    except (urllib.error.URLError, OSError):
        return "not_running" if not is_listening(host, port) else "unreachable"


def request_query_vectors(
    texts: list[str],
    model_id: str,
    model_revision: str,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    token_path: Path | None = None,
) -> list[list[float]] | None:
    """Query vectors from the shared server's resident model, or None. ADR 0016.

    None covers every way it can fail to answer: no server, one still warming, an
    older one, a busy one, or another model. The caller then encodes by itself.
    """
    token = read_token(token_path)
    if token is None:
        return None
    body = {"model": model_id, "revision": model_revision, "texts": texts}
    shown = f"[{host}]" if ":" in host else host
    request = urllib.request.Request(
        f"http://{shown}:{port}{QUERY_VECTORS_PATH}",
        data=json.dumps(body).encode("utf-8"),
        method="POST",
        headers={**bearer_headers(token), "Content-Type": "application/json"},
    )
    # The text is private: never through a proxy the environment names.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=QUERY_VECTORS_SECONDS) as response:
            raw = response.read(MAX_QUERY_VECTORS_ANSWER_BYTES + 1)
        return _vectors_in(raw, len(texts))
    except (OSError, ValueError, http.client.HTTPException):
        return None


def _vectors_in(raw: bytes, count: int) -> list[list[float]] | None:
    """`count` finite vectors of one width, or None."""
    if len(raw) > MAX_QUERY_VECTORS_ANSWER_BYTES:
        return None
    answer = json.loads(raw)
    vectors = answer.get("vectors") if isinstance(answer, dict) else None
    if not isinstance(vectors, list) or len(vectors) != count:
        return None
    if not all(isinstance(vector, list) and vector for vector in vectors):
        return None
    if len({len(vector) for vector in vectors}) != 1:
        return None
    if not all(_is_finite_number(value) for vector in vectors for value in vector):
        return None
    return vectors


def _is_finite_number(value: object) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def is_listening(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT) -> bool:
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as probe:
        probe.settimeout(1.0)
        return probe.connect_ex((host, port)) == 0


IDENTITY_SECONDS = 3.0


def holder_identity(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT) -> str:
    """Who holds the port: `llm_wiki`, `llm_wiki_warming`, `other` or `nobody`.

    An unauthenticated request to our endpoint is refused with 401 and the
    `llm-wiki` realm; nothing else answers that way. A server that is still
    warming has bound and listens but does not answer yet.
    """
    shown = f"[{host}]" if ":" in host else host
    request = urllib.request.Request(f"http://{shown}:{port}{MCP_ENDPOINT_PATH}", method="GET")
    try:
        with urllib.request.urlopen(request, timeout=IDENTITY_SECONDS):
            return "other"
    except urllib.error.HTTPError as error:
        realm = error.headers.get("www-authenticate", "")
        return "llm_wiki" if error.code == 401 and 'realm="llm-wiki"' in realm else "other"
    except TimeoutError:
        return "llm_wiki_warming"
    except urllib.error.URLError as error:
        if isinstance(error.reason, TimeoutError):
            return "llm_wiki_warming"
        return "nobody" if not is_listening(host, port) else "other"
    except OSError:
        return "nobody" if not is_listening(host, port) else "other"


def wait_until_stopped(host: str, port: int, seconds: float = STOP_WAIT_SECONDS) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if not is_listening(host, port):
            return True
        time.sleep(0.5)
    return not is_listening(host, port)


START_WAIT_SECONDS = 30


def wait_until_listening(host: str, port: int, seconds: float = START_WAIT_SECONDS) -> bool:
    """The server binds before it warms, so listening means it started."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if is_listening(host, port):
            return True
        time.sleep(0.5)
    return is_listening(host, port)


def _task_state() -> str | None:
    """The logon task's state (`Running`, `Ready`, ...), or None without one.

    Read through PowerShell because `schtasks /Query` prints it localized.
    """
    if os.name != "nt":
        return None
    try:
        completed = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                f"(Get-ScheduledTask -TaskName '{TASK_NAME}' -ErrorAction Stop).State",
            ],
            capture_output=True,
            text=True,
            timeout=REQUEST_SECONDS * 3,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    return completed.stdout.strip() or None


def _wait_until_task_idle(seconds: float = STOP_WAIT_SECONDS) -> bool:
    """Wait for the old task instance to end.

    The server stops listening before its process exits, and the task runs with
    `MultipleInstances IgnoreNew`: a start that arrives while the old instance
    still counts as running is dropped without an error.
    """
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if _task_state() != "Running":
            return True
        time.sleep(0.5)
    return _task_state() != "Running"


def _run_scheduled_task() -> bool:
    """Start the logon task, so the new server runs where the old one did."""
    if os.name != "nt" or _task_state() is None:
        return False
    if not _wait_until_task_idle():
        return False
    try:
        completed = subprocess.run(
            ["schtasks", "/Run", "/TN", TASK_NAME],
            capture_output=True,
            timeout=REQUEST_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return completed.returncode == 0


def launchd_domain() -> str:
    return f"gui/{os.getuid()}"


def _launchd_print() -> str | None:
    """`launchctl print` of the LaunchAgent, or None when it is not loaded."""
    if sys.platform != "darwin":
        return None
    try:
        completed = subprocess.run(
            ["launchctl", "print", f"{launchd_domain()}/{LAUNCHD_LABEL}"],
            capture_output=True,
            text=True,
            timeout=REQUEST_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return completed.stdout if completed.returncode == 0 else None


def launchd_job_loaded() -> bool:
    return _launchd_print() is not None


def launchd_job_running() -> bool:
    printed = _launchd_print()
    return printed is not None and any(
        line.strip() == "state = running" for line in printed.splitlines()
    )


def _kickstart_launchd_job(seconds: float = STOP_WAIT_SECONDS) -> bool:
    """Start the LaunchAgent, so the new server runs where the old one did.

    The server stops listening before its process exits, and `kickstart`
    without `-k` does nothing to a job that still runs, so it waits first.
    """
    if not launchd_job_loaded():
        return False
    deadline = time.monotonic() + seconds
    while launchd_job_running():
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.5)
    try:
        completed = subprocess.run(
            ["launchctl", "kickstart", f"{launchd_domain()}/{LAUNCHD_LABEL}"],
            capture_output=True,
            timeout=REQUEST_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return completed.returncode == 0


def _detached_flags() -> int:
    flags = 0
    for name in ("DETACHED_PROCESS", "CREATE_NEW_PROCESS_GROUP", "CREATE_NO_WINDOW"):
        flags |= getattr(subprocess, name, 0)
    return flags


def _spawn_detached(host: str, port: int, log_path: Path) -> bool:
    """Start the server outside the caller's process tree when no task exists."""
    script = Path(__file__).resolve().parent / "mcp_http.py"
    command = [sys.executable, str(script), "--ensure", "--host", host, "--port", str(port)]
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(log_path, "ab") as log:
        options = {"stdin": subprocess.DEVNULL, "stdout": log, "stderr": log}
        if os.name == "nt":
            breakaway = getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0)
            try:
                subprocess.Popen(command, creationflags=_detached_flags() | breakaway, **options)
                return True
            except OSError:
                # A job that forbids breakaway keeps the child; it still serves.
                subprocess.Popen(command, creationflags=_detached_flags(), **options)
                return True
        subprocess.Popen(command, start_new_session=True, **options)
        return True


def server_log_path() -> Path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from memory_state import STATE_ROOT

    return Path(STATE_ROOT) / "logs" / "mcp-http.log"


def start_server(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT) -> str:
    if _run_scheduled_task():
        return "task"
    if _kickstart_launchd_job():
        return "launchd"
    _spawn_detached(host, port, server_log_path())
    return "detached"


def restart_shared_server(
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    token_path: Path | None = None,
) -> dict:
    """Bring a running shared server onto the code now on disk.

    A server that is not running stays stopped: only a running one is restarted,
    so an operator who never opted in never gets one. Stateless transport means
    clients keep their configuration and reconnect on their next call.
    """
    stopped = request_shutdown(host, port, token_path)
    if stopped == "not_running":
        return {"status": "not_running"}
    if stopped != "stopping":
        return {"status": "not_stopped", "reason": stopped}
    if not wait_until_stopped(host, port):
        return {"status": "not_stopped", "reason": "stop_timeout"}
    via = start_server(host, port)
    if not wait_until_listening(host, port):
        return {"status": "not_started", "via": via}
    return {"status": "restarted", "via": via}
