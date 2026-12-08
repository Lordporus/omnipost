"""Shared harness, isolation guards, mock HTTP servers, and CLI/MCP drivers for OmniPost v4.0 E2E tests."""

from __future__ import annotations

import hashlib
import json
import os
import queue
import subprocess
import sys
import threading
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
_REAL_HOME = Path.home()
_REAL_OMNIPOST_DIR = _REAL_HOME / ".omnipost"
_GUARDED_ROOT_FILES = (
    REPO_ROOT / "config.json",
    REPO_ROOT / "state.json",
    REPO_ROOT / ".env",
)

_EXTERNAL_MOCK_HOSTS = {
    "api.polar.sh",
    "api.x.com",
    "api.twitter.com",
    "api.linkedin.com",
    "bsky.social",
    "api.github.com",
    "github.com",
    "raw.githubusercontent.com",
    "opengraph.githubassets.com",
    "hn.algolia.com",
    "generativelanguage.googleapis.com",
    "api.openai.com",
    "api.anthropic.com",
    "openrouter.ai",
    "graph.threads.net",
}

_LEAKABLE_ENV_VARS = (
    "OMNIPOST_PROFILE",
    "OMNIPOST_POLAR_ORGANIZATION_ID",
    "OMNIPOST_X_ACCESS_TOKEN",
    "OMNIPOST_LINKEDIN_ACCESS_TOKEN",
    "OMNIPOST_LINKEDIN_PERSON_URN",
    "BSKY_IDENTIFIER",
    "BSKY_APP_PASSWORD",
    "GEMINI_API_KEY",
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "OPENROUTER_API_KEY",
)


def _file_snapshot(path: Path) -> tuple[bool, str | None, int | None]:
    if not path.exists():
        return (False, None, None)
    st = path.stat()
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    return (True, digest, st.st_mtime_ns)


def _dir_snapshot(path: Path) -> dict[str, tuple[str, int]]:
    if not path.exists():
        return {}
    entries: dict[str, tuple[str, int]] = {}
    for child in sorted(path.rglob("*")):
        if child.is_file():
            rel = str(child.relative_to(path))
            st = child.stat()
            entries[rel] = (hashlib.sha256(child.read_bytes()).hexdigest(), st.st_mtime_ns)
    return entries


@pytest.fixture(autouse=True)
def root_files_guard():
    """Verify repo root live files and real user ~/.omnipost are never mutated by any E2E test."""
    before_files = {p: _file_snapshot(p) for p in _GUARDED_ROOT_FILES}
    before_real_omnipost_exists = _REAL_OMNIPOST_DIR.exists()
    before_real_omnipost = _dir_snapshot(_REAL_OMNIPOST_DIR)
    yield
    for p, expected in before_files.items():
        actual = _file_snapshot(p)
        assert actual == expected, (
            f"Root file {p} was mutated during E2E test! before={expected}, after={actual}"
        )
    assert _REAL_OMNIPOST_DIR.exists() == before_real_omnipost_exists, (
        f"Real user directory {_REAL_OMNIPOST_DIR} existence changed during E2E test!"
    )
    assert _dir_snapshot(_REAL_OMNIPOST_DIR) == before_real_omnipost, (
        f"Real user directory {_REAL_OMNIPOST_DIR} contents changed during E2E test!"
    )


@pytest.fixture()
def isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Create an isolated home dir and redirect both USERPROFILE and HOME for Windows + POSIX."""
    home_dir = tmp_path / "home"
    home_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("USERPROFILE", str(home_dir))
    monkeypatch.setenv("HOME", str(home_dir))
    for var in _LEAKABLE_ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    return home_dir


@pytest.fixture()
def isolated_workspace(tmp_path: Path) -> Path:
    """Create an isolated temp workspace directory outside REPO_ROOT."""
    ws = tmp_path / "workspace"
    ws.mkdir(parents=True, exist_ok=True)
    return ws


@dataclass
class RecordedRequest:
    method: str
    path: str
    query: str
    headers: dict[str, str]
    raw_body: bytes
    json_body: Any = None


@dataclass
class RouteResponse:
    status: int = 200
    json_body: Any = field(default_factory=dict)
    raw_body: bytes | None = None
    headers: dict[str, str] = field(default_factory=dict)
    handler: Callable[[RecordedRequest], RouteResponse] | None = None


class MockApiServer:
    """Ephemeral IPv4 local ThreadingHTTPServer recording requests and mocking external APIs."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.requests: list[RecordedRequest] = []
        self._routes: list[tuple[str, str, RouteResponse]] = []
        self._last_bsky_text: str = "Shipped v4.0"
        self._install_default_routes()

        outer = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _handle_any(self) -> None:
                length = int(self.headers.get("Content-Length", "0") or "0")
                raw_body = self.rfile.read(length) if length > 0 else b""
                parsed = urllib.parse.urlsplit(self.path)
                json_body = None
                if raw_body:
                    try:
                        json_body = json.loads(raw_body.decode("utf-8"))
                    except Exception:
                        json_body = None

                rec = RecordedRequest(
                    method=self.command.upper(),
                    path=parsed.path,
                    query=parsed.query,
                    headers={k.lower(): v for k, v in self.headers.items()},
                    raw_body=raw_body,
                    json_body=json_body,
                )
                resp = outer._dispatch(rec)

                body_bytes = (
                    resp.raw_body
                    if resp.raw_body is not None
                    else json.dumps(resp.json_body).encode("utf-8")
                )
                self.send_response(resp.status)
                content_type = resp.headers.get("Content-Type") or resp.headers.get(
                    "content-type", "application/json; charset=utf-8"
                )
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body_bytes)))
                for hk, hv in resp.headers.items():
                    if hk.lower() not in {"content-type", "content-length"}:
                        self.send_header(hk, hv)
                self.end_headers()
                self.wfile.write(body_bytes)

            def do_GET(self) -> None:  # noqa: N802
                self._handle_any()

            def do_POST(self) -> None:  # noqa: N802
                self._handle_any()

            def do_PUT(self) -> None:  # noqa: N802
                self._handle_any()

            def do_DELETE(self) -> None:  # noqa: N802
                self._handle_any()

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def _install_default_routes(self) -> None:
        def _polar_activate(req: RecordedRequest) -> RouteResponse:
            body = req.json_body if isinstance(req.json_body, dict) else {}
            return RouteResponse(
                status=200,
                json_body={
                    "id": "act_default_001",
                    "license_key_id": "lk_default_001",
                    "label": body.get("label", "omnipost-cli"),
                    "meta": {"tier": "pro", **(body.get("meta") or {})},
                    "license_key": {
                        "id": "lk_default_001",
                        "key": body.get("key", ""),
                        "status": "granted",
                        "limit_activations": 2,
                        "validations": 1,
                        "expires_at": None,
                        "meta": {"tier": "pro"},
                    },
                },
            )

        def _x_create_tweet(req: RecordedRequest) -> RouteResponse:
            body = req.json_body if isinstance(req.json_body, dict) else {}
            return RouteResponse(
                status=201,
                json_body={"data": {"id": "1800000000000000001", "text": body.get("text", "")}},
            )

        def _linkedin_create_post(req: RecordedRequest) -> RouteResponse:
            return RouteResponse(
                status=201,
                json_body={"id": "urn:li:share:7200000000000000001"},
                headers={"x-restli-id": "urn:li:share:7200000000000000001"},
            )

        def _bsky_create_session(req: RecordedRequest) -> RouteResponse:
            body = req.json_body if isinstance(req.json_body, dict) else {}
            pw = str(body.get("password") or "")
            if not pw or pw == "BSKY_APP_PASSWORD":
                return RouteResponse(
                    status=401,
                    json_body={
                        "error": "AuthenticationRequired",
                        "message": "Invalid identifier or password",
                    },
                )
            return RouteResponse(
                status=200,
                json_body={
                    "did": "did:plc:mockbsky123",
                    "handle": "builder.bsky.social",
                    "accessJwt": "mock-bsky-access-jwt",
                    "refreshJwt": "mock-bsky-refresh-jwt",
                },
            )

        def _bsky_create_record(req: RecordedRequest) -> RouteResponse:
            body = req.json_body if isinstance(req.json_body, dict) else {}
            record = body.get("record") if isinstance(body.get("record"), dict) else {}
            text = str(record.get("text") or "").strip()
            if text:
                with self._lock:
                    self._last_bsky_text = text
            return RouteResponse(
                status=200,
                json_body={
                    "uri": "at://did:plc:mockbsky123/app.bsky.feed.post/3kmockpost001",
                    "cid": "bafyreimockrecordcid001",
                },
            )

        def _bsky_get_record(_req: RecordedRequest) -> RouteResponse:
            with self._lock:
                text = self._last_bsky_text
            return RouteResponse(
                status=200,
                json_body={
                    "uri": "at://did:plc:mockbsky123/app.bsky.feed.post/3kmockpost001",
                    "cid": "bafyreimockrecordcid001",
                    "value": {"text": text},
                },
            )

        mock_llm_json = json.dumps(
            {
                "headline": "Deterministic State Machines Beat Fragile Agent Loops",
                "body": (
                    "In production automation, unbounded retry loops cause duplicate writes and silent state drift. "
                    "Using an explicit transition ledger keeps multi-channel publishing atomic and auditable."
                ),
                "points": [
                    "Explicit state transitions prevent duplicate social posts across retries",
                    "Profile-scoped workspaces isolate client credentials and artifacts",
                    "Read-back verification confirms every published record before advancing",
                ],
                "takeaway": "Verify every state transition before advancing the pipeline.",
                "category": "AI ARCHITECTURE",
                "x": (
                    "Deterministic state machines beat fragile prompt loops in production.\n\n"
                    "Explicit transition ledgers prevent duplicate writes. How do you guard retries?"
                ),
                "bluesky": (
                    "Deterministic state machines beat fragile prompt loops in production.\n\n"
                    "Explicit transition ledgers keep publishing atomic. #BuildInPublic #OpenSource"
                ),
                "threads": (
                    "Deterministic state machines beat fragile prompt loops in production.\n\n"
                    "What failure mode forced you to add an explicit state ledger?"
                ),
                "linkedin": (
                    "Deterministic state machines beat fragile prompt loops in production.\n\n"
                    "Unbounded retry loops cause duplicate writes and state drift across channels.\n\n"
                    "Explicit transition ledgers and read-back verification keep multi-platform publishing atomic and auditable.\n\n"
                    "#StateMachines #SystemsDesign #BuildInPublic"
                ),
            }
        )

        self.set_route("POST", "/v1/customer-portal/license-keys/activate", handler=_polar_activate)
        self.set_route("POST", "/2/tweets", handler=_x_create_tweet)
        self.set_route("POST", "/rest/posts", handler=_linkedin_create_post)
        self.set_route("POST", "/xrpc/com.atproto.server.createSession", handler=_bsky_create_session)
        self.set_route(
            "POST",
            "/xrpc/com.atproto.repo.uploadBlob",
            status=200,
            json_body={
                "blob": {
                    "$type": "blob",
                    "ref": {"$link": "bafkreimockblobcid001"},
                    "mimeType": "image/png",
                    "size": 128,
                }
            },
        )
        self.set_route("POST", "/xrpc/com.atproto.repo.createRecord", handler=_bsky_create_record)
        self.set_route("GET", "/xrpc/com.atproto.repo.getRecord", handler=_bsky_get_record)
        self.set_route(
            "GET",
            "/repos/",
            status=200,
            json_body={
                "full_name": "example/omnipost",
                "description": "Deterministic publishing engine",
                "stargazers_count": 420,
                "language": "Python",
                "html_url": "https://github.com/example/omnipost",
            },
        )
        self.set_route("GET", "/api/v1/", status=200, json_body={"hits": []})
        self.set_route(
            "POST",
            "/v1/chat/completions",
            status=200,
            json_body={"choices": [{"message": {"content": mock_llm_json}}]},
        )
        self.set_route(
            "POST",
            "/v1beta/",
            status=200,
            json_body={"candidates": [{"content": {"parts": [{"text": mock_llm_json}]}}]},
        )
        self.set_route(
            "POST",
            "/v1/messages",
            status=200,
            json_body={"content": [{"type": "text", "text": mock_llm_json}]},
        )
        self.set_route(
            "GET",
            "/example/",
            status=200,
            raw_body=(
                b'<html><head><meta property="og:image" '
                b'content="https://opengraph.githubassets.com/1/example/omnipost" />'
                b"</head><body><h1>example/omnipost</h1></body></html>"
            ),
            headers={"Content-Type": "text/html; charset=utf-8"},
        )
        self.set_route(
            "GET",
            "/1/example/",
            status=200,
            raw_body=make_valid_png_bytes(),
            headers={"Content-Type": "image/png"},
        )

    def set_route(
        self,
        method: str,
        path_prefix: str,
        *,
        status: int = 200,
        json_body: Any = None,
        raw_body: bytes | None = None,
        headers: dict[str, str] | None = None,
        handler: Callable[[RecordedRequest], RouteResponse] | None = None,
    ) -> None:
        resp = RouteResponse(
            status=status,
            json_body={} if json_body is None else json_body,
            raw_body=raw_body,
            headers=headers or {},
            handler=handler,
        )
        with self._lock:
            self._routes = [
                r for r in self._routes if not (r[0] == method.upper() and r[1] == path_prefix)
            ]
            self._routes.insert(0, (method.upper(), path_prefix, resp))

    def _dispatch(self, req: RecordedRequest) -> RouteResponse:
        with self._lock:
            self.requests.append(req)
            routes = list(self._routes)
        for method, prefix, resp in routes:
            if req.method == method and req.path.startswith(prefix):
                if resp.handler is not None:
                    return resp.handler(req)
                return resp
        return RouteResponse(status=404, json_body={"error": f"No mock route for {req.method} {req.path}"})

    @property
    def port(self) -> int:
        return int(self._server.server_address[1])

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def requests_for(self, path_substring: str) -> list[RecordedRequest]:
        with self._lock:
            return [r for r in self.requests if path_substring in r.path]

    def clear_requests(self) -> None:
        with self._lock:
            self.requests.clear()

    def start(self) -> MockApiServer:
        self._thread.start()
        return self

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    def __enter__(self) -> MockApiServer:
        return self.start()

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.stop()


@pytest.fixture()
def mock_http_server():
    """Yield a running local IPv4 MockApiServer."""
    with MockApiServer() as srv:
        yield srv


def _rewrite_external_url(url: str, base_url: str) -> tuple[str, str | None]:
    parsed = urllib.parse.urlsplit(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme in {"http", "https"} and host in _EXTERNAL_MOCK_HOSTS:
        mock_parsed = urllib.parse.urlsplit(base_url)
        rewritten = urllib.parse.urlunsplit(
            (mock_parsed.scheme, mock_parsed.netloc, parsed.path, parsed.query, parsed.fragment)
        )
        return rewritten, parsed.netloc
    return url, None


def route_https_to_mock(monkeypatch: pytest.MonkeyPatch, mock_server: MockApiServer) -> None:
    """Redirect in-process requests & urllib calls (including redirects) for external hosts to MockApiServer."""
    base_url = mock_server.base_url

    try:
        import requests

        orig_session_send = requests.Session.send

        def _mocked_session_send(self, request, **kwargs):
            new_url, orig_host = _rewrite_external_url(str(request.url), base_url)
            if orig_host:
                request.url = new_url
                request.headers["X-Original-Host"] = orig_host
            return orig_session_send(self, request, **kwargs)

        monkeypatch.setattr(requests.Session, "send", _mocked_session_send)
    except ImportError:
        pass

    orig_urlopen = urllib.request.urlopen

    def _mocked_urlopen(url, *args, **kwargs):
        if isinstance(url, urllib.request.Request):
            new_url, orig_host = _rewrite_external_url(url.full_url, base_url)
            if orig_host:
                url = urllib.request.Request(
                    new_url,
                    data=url.data,
                    headers={**dict(url.header_items()), "X-Original-Host": orig_host},
                    origin_req_host=url.origin_req_host,
                    unverifiable=url.unverifiable,
                    method=url.get_method(),
                )
        else:
            new_url, orig_host = _rewrite_external_url(str(url), base_url)
            if orig_host:
                data_arg = args[0] if args else kwargs.pop("data", None)
                if args:
                    args = args[1:]
                url = urllib.request.Request(
                    new_url,
                    data=data_arg,
                    headers={"X-Original-Host": orig_host},
                )
            else:
                url = new_url
        return orig_urlopen(url, *args, **kwargs)

    monkeypatch.setattr(urllib.request, "urlopen", _mocked_urlopen)

    orig_redirect_request = urllib.request.HTTPRedirectHandler.redirect_request

    def _mocked_redirect_request(self, req, fp, code, msg, headers, newurl):
        rewritten, orig_host = _rewrite_external_url(str(newurl), base_url)
        new_req = orig_redirect_request(self, req, fp, code, msg, headers, rewritten)
        if new_req is not None:
            if orig_host:
                new_req.add_header("X-Original-Host", orig_host)
            elif new_req.has_header("X-original-host"):
                new_req.remove_header("X-original-host")
        return new_req

    monkeypatch.setattr(urllib.request.HTTPRedirectHandler, "redirect_request", _mocked_redirect_request)


_SITECUSTOMIZE_TEMPLATE = '''import os
import urllib.parse
import urllib.request

_MOCK_BASE = os.environ.get("OMNIPOST_E2E_MOCK_URL", "")
_HOSTS = {hosts!r}

def _rewrite(url):
    p = urllib.parse.urlsplit(str(url))
    if p.scheme in ("http", "https") and (p.hostname or "").lower() in _HOSTS and _MOCK_BASE:
        mp = urllib.parse.urlsplit(_MOCK_BASE)
        return urllib.parse.urlunsplit((mp.scheme, mp.netloc, p.path, p.query, p.fragment)), p.netloc
    return str(url), None

if _MOCK_BASE:
    _orig_urlopen = urllib.request.urlopen
    def _e2e_urlopen(url, *args, **kwargs):
        if isinstance(url, urllib.request.Request):
            new_u, orig_h = _rewrite(url.full_url)
            if orig_h:
                hdrs = dict(url.header_items())
                hdrs["X-Original-Host"] = orig_h
                url = urllib.request.Request(
                    new_u, data=url.data, headers=hdrs,
                    origin_req_host=url.origin_req_host,
                    unverifiable=url.unverifiable, method=url.get_method(),
                )
        else:
            new_u, orig_h = _rewrite(url)
            if orig_h:
                data_arg = args[0] if args else kwargs.pop("data", None)
                if args:
                    args = args[1:]
                url = urllib.request.Request(
                    new_u, data=data_arg, headers={{"X-Original-Host": orig_h}},
                )
            else:
                url = new_u
        return _orig_urlopen(url, *args, **kwargs)
    urllib.request.urlopen = _e2e_urlopen

    _orig_redir = urllib.request.HTTPRedirectHandler.redirect_request
    def _e2e_redir(self, req, fp, code, msg, headers, newurl):
        rewritten, orig_h = _rewrite(newurl)
        new_req = _orig_redir(self, req, fp, code, msg, headers, rewritten)
        if new_req is not None:
            if orig_h:
                new_req.add_header("X-Original-Host", orig_h)
            elif new_req.has_header("X-original-host"):
                new_req.remove_header("X-original-host")
        return new_req
    urllib.request.HTTPRedirectHandler.redirect_request = _e2e_redir

    try:
        import requests
        _orig_send = requests.Session.send
        def _e2e_send(self, request, **kwargs):
            new_u, orig_h = _rewrite(request.url)
            if orig_h:
                request.url = new_u
                request.headers["X-Original-Host"] = orig_h
            return _orig_send(self, request, **kwargs)
        requests.Session.send = _e2e_send
    except Exception:
        pass
'''


def _prepare_subprocess_env(
    home_dir: Path,
    *,
    extra_env: dict[str, str] | None = None,
    mock_server: MockApiServer | None = None,
    site_dir: Path | None = None,
) -> dict[str, str]:
    env = os.environ.copy()
    for var in _LEAKABLE_ENV_VARS:
        env.pop(var, None)
    env["USERPROFILE"] = str(home_dir)
    env["HOME"] = str(home_dir)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"

    py_parts: list[str] = []
    if mock_server is not None and site_dir is not None:
        site_dir.mkdir(parents=True, exist_ok=True)
        (site_dir / "sitecustomize.py").write_text(
            _SITECUSTOMIZE_TEMPLATE.format(hosts=sorted(_EXTERNAL_MOCK_HOSTS)),
            encoding="utf-8",
        )
        py_parts.append(str(site_dir))
        env["OMNIPOST_E2E_MOCK_URL"] = mock_server.base_url
    py_parts.append(str(REPO_ROOT))
    if env.get("PYTHONPATH"):
        py_parts.append(env["PYTHONPATH"])
    env["PYTHONPATH"] = os.pathsep.join(py_parts)

    if extra_env:
        env.update(extra_env)
    return env


def run_cli(
    args: list[str],
    *,
    home_dir: Path,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    input_text: str | None = None,
    mock_server: MockApiServer | None = None,
    site_dir: Path | None = None,
    timeout: float = 30.0,
) -> subprocess.CompletedProcess[str]:
    """Run `[sys.executable, '-m', 'omnipost.cli', *args]` in an isolated UTF-8 subprocess."""
    proc_env = _prepare_subprocess_env(
        home_dir,
        extra_env=env,
        mock_server=mock_server,
        site_dir=site_dir or (home_dir.parent / "_e2e_site"),
    )
    return subprocess.run(
        [sys.executable, "-m", "omnipost.cli", *args],
        cwd=str(cwd or REPO_ROOT),
        env=proc_env,
        input=input_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


@pytest.fixture()
def cli_runner(isolated_home: Path, tmp_path: Path):
    """Convenience CLI runner bound to the test's isolated_home."""
    site_dir = tmp_path / "_e2e_site"

    def _run(
        args: list[str],
        *,
        cwd: Path | None = None,
        env: dict[str, str] | None = None,
        input_text: str | None = None,
        mock_server: MockApiServer | None = None,
        timeout: float = 30.0,
    ) -> subprocess.CompletedProcess[str]:
        return run_cli(
            args,
            home_dir=isolated_home,
            cwd=cwd,
            env=env,
            input_text=input_text,
            mock_server=mock_server,
            site_dir=site_dir,
            timeout=timeout,
        )

    return _run


class McpStdioClient:
    """Line-delimited JSON-RPC 2.0 client over `omnipost mcp` subprocess pipes."""

    def __init__(
        self,
        *,
        home_dir: Path,
        profile: str | None = None,
        cwd: Path | None = None,
        env: dict[str, str] | None = None,
        mock_server: MockApiServer | None = None,
        site_dir: Path | None = None,
    ) -> None:
        self._home_dir = home_dir
        self._profile = profile
        self._cwd = cwd or REPO_ROOT
        self._proc_env = _prepare_subprocess_env(
            home_dir,
            extra_env=env,
            mock_server=mock_server,
            site_dir=site_dir or (home_dir.parent / "_e2e_site"),
        )
        self._proc: subprocess.Popen[str] | None = None
        self._stdout_q: queue.Queue[str | None] = queue.Queue()
        self._stderr_chunks: list[str] = []
        self._stdout_thread: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None

    def __enter__(self) -> McpStdioClient:
        cmd = [sys.executable, "-m", "omnipost.cli", "mcp"]
        if self._profile:
            cmd.extend(["--profile", self._profile])
        self._proc = subprocess.Popen(
            cmd,
            cwd=str(self._cwd),
            env=self._proc_env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )

        def _pump_stdout() -> None:
            assert self._proc and self._proc.stdout
            for line in self._proc.stdout:
                self._stdout_q.put(line)
            self._stdout_q.put(None)

        def _pump_stderr() -> None:
            assert self._proc and self._proc.stderr
            for line in self._proc.stderr:
                self._stderr_chunks.append(line)

        self._stdout_thread = threading.Thread(target=_pump_stdout, daemon=True)
        self._stderr_thread = threading.Thread(target=_pump_stderr, daemon=True)
        self._stdout_thread.start()
        self._stderr_thread.start()
        return self

    def send_raw(self, line: str) -> None:
        assert self._proc and self._proc.stdin
        if not line.endswith("\n"):
            line += "\n"
        self._proc.stdin.write(line)
        self._proc.stdin.flush()

    def send_notification(self, method: str, params: dict[str, Any] | None = None) -> None:
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        self.send_raw(json.dumps(payload))

    def read_line_raw(self, timeout: float = 15.0) -> str | None:
        try:
            return self._stdout_q.get(timeout=timeout)
        except queue.Empty as exc:
            stderr_so_far = "".join(self._stderr_chunks)
            raise TimeoutError(
                f"Timed out waiting {timeout}s for MCP stdout line. stderr={stderr_so_far!r}"
            ) from exc

    def request(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        req_id: int | str = 1,
        timeout: float = 15.0,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            payload["params"] = params
        self.send_raw(json.dumps(payload))
        line = self.read_line_raw(timeout=timeout)
        assert line is not None, f"MCP server closed stdout unexpectedly. stderr={''.join(self._stderr_chunks)!r}"
        parsed = json.loads(line)
        assert isinstance(parsed, dict), f"MCP stdout line is not a JSON object: {line!r}"
        return parsed

    def call_tool(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        *,
        req_id: int | str = 10,
        timeout: float = 15.0,
    ) -> dict[str, Any]:
        return self.request(
            "tools/call",
            {"name": name, "arguments": arguments or {}},
            req_id=req_id,
            timeout=timeout,
        )

    def close(self, timeout: float = 10.0) -> tuple[int, str]:
        assert self._proc is not None
        if self._proc.stdin and not self._proc.stdin.closed:
            self._proc.stdin.close()
        rc = self._proc.wait(timeout=timeout)
        if self._stdout_thread:
            self._stdout_thread.join(timeout=2.0)
        if self._stderr_thread:
            self._stderr_thread.join(timeout=2.0)
        return rc, "".join(self._stderr_chunks)

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self._proc and self._proc.poll() is None:
            try:
                if self._proc.stdin and not self._proc.stdin.closed:
                    self._proc.stdin.close()
                self._proc.wait(timeout=5.0)
            except Exception:
                self._proc.kill()
                self._proc.wait(timeout=5.0)


@pytest.fixture()
def mcp_client_factory(isolated_home: Path, tmp_path: Path):
    """Factory creating McpStdioClient instances bound to isolated_home."""
    site_dir = tmp_path / "_e2e_site"

    def _create(
        *,
        profile: str | None = None,
        cwd: Path | None = None,
        env: dict[str, str] | None = None,
        mock_server: MockApiServer | None = None,
    ) -> McpStdioClient:
        return McpStdioClient(
            home_dir=isolated_home,
            profile=profile,
            cwd=cwd,
            env=env,
            mock_server=mock_server,
            site_dir=site_dir,
        )

    return _create


def make_minimal_png_bytes() -> bytes:
    """Return a valid 1x1 PNG file payload without external asset dependencies."""
    import struct
    import zlib

    def _chunk(tag: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + tag
            + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        )

    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    idat = zlib.compress(b"\x00\xff\x00\x00")
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")


def make_valid_png_bytes(width: int = 200, height: int = 200) -> bytes:
    """Return a deterministic >=200x200 PNG passing github_capture.is_valid_repo_screenshot."""
    import io
    import random
    from PIL import Image, ImageDraw

    rng = random.Random(42)
    img = Image.new("RGB", (width, height))
    px = img.load()
    for y in range(height):
        for x in range(width):
            px[x, y] = (rng.randint(0, 255), rng.randint(0, 255), rng.randint(0, 255))
    draw = ImageDraw.Draw(img)
    draw.rectangle([20, 40, width - 20, height - 40], fill=(30, 120, 220), outline=(255, 255, 255), width=3)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def build_temp_dist(tmp_path: Path) -> Path:
    """Build a wheel (when `wheel` is installed) or sdist in an isolated temp copy of REPO_ROOT."""
    import importlib.util
    import shutil

    src_copy = tmp_path / "pkg_src"
    src_copy.mkdir(parents=True, exist_ok=True)
    for fname in ("pyproject.toml", "README.md", "MANIFEST.in"):
        src_file = REPO_ROOT / fname
        if src_file.exists():
            shutil.copy2(src_file, src_copy / fname)
    for pkg_dir in ("omnipost", "scripts", "adapters", "render"):
        src_pkg = REPO_ROOT / pkg_dir
        if src_pkg.exists():
            shutil.copytree(
                src_pkg,
                src_copy / pkg_dir,
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
            )

    dist_dir = tmp_path / "dist"
    dist_dir.mkdir(parents=True, exist_ok=True)
    has_wheel = importlib.util.find_spec("wheel") is not None
    if has_wheel:
        cmd = [sys.executable, "-m", "build", "--no-isolation", "--wheel", "--outdir", str(dist_dir)]
    else:
        cmd = [
            sys.executable,
            "-m",
            "build",
            "--no-isolation",
            "--skip-dependency-check",
            "--sdist",
            "--outdir",
            str(dist_dir),
        ]
    proc = subprocess.run(
        cmd,
        cwd=str(src_copy),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    assert proc.returncode == 0, f"Distribution build failed: {proc.stderr}\n{proc.stdout}"
    archives = list(dist_dir.glob("omnipost-*.whl")) if has_wheel else list(dist_dir.glob("omnipost-*.tar.gz"))
    assert len(archives) == 1, f"Expected 1 distribution archive in {dist_dir}, got {archives}"
    return archives[0]


def inspect_dist_archive(dist_path: Path) -> tuple[set[str], str]:
    """Return normalized member paths and entry_points.txt text from a .whl or .tar.gz archive."""
    import tarfile
    import zipfile

    if dist_path.suffix == ".whl":
        with zipfile.ZipFile(dist_path) as zf:
            names = set(zf.namelist())
            ep_files = [n for n in names if n.endswith("entry_points.txt")]
            assert len(ep_files) == 1, f"Expected 1 entry_points.txt in wheel, got {ep_files}"
            ep_text = zf.read(ep_files[0]).decode("utf-8")
        return names, ep_text

    with tarfile.open(dist_path, "r:gz") as tf:
        raw_members = [m.name for m in tf.getmembers() if m.isfile()]
        prefix = raw_members[0].split("/", 1)[0] + "/" if raw_members and "/" in raw_members[0] else ""
        names = {m[len(prefix) :] if prefix and m.startswith(prefix) else m for m in raw_members}
        ep_files = [m for m in raw_members if m.endswith("entry_points.txt")]
        assert len(ep_files) == 1, f"Expected 1 entry_points.txt in sdist, got {ep_files}"
        ep_member = tf.extractfile(ep_files[0])
        assert ep_member is not None
        ep_text = ep_member.read().decode("utf-8")
    return names, ep_text


def extract_dist_package_root(dist_path: Path, dest_dir: Path) -> Path:
    """Extract a .whl or .tar.gz archive and return the directory containing top-level packages."""
    import tarfile
    import zipfile

    dest_dir.mkdir(parents=True, exist_ok=True)
    if dist_path.suffix == ".whl":
        with zipfile.ZipFile(dist_path) as zf:
            zf.extractall(dest_dir)
        return dest_dir

    with tarfile.open(dist_path, "r:gz") as tf:
        tf.extractall(dest_dir, filter="data")
    roots = [p for p in dest_dir.iterdir() if p.is_dir() and (p / "omnipost").is_dir()]
    assert len(roots) == 1, f"Expected 1 extracted sdist root in {dest_dir}, got {list(dest_dir.iterdir())}"
    return roots[0]


def assert_doctor_cli_json(
    proc: subprocess.CompletedProcess[str],
    *,
    expected_tier: str | None = None,
) -> dict[str, Any] | list[Any]:
    """Validate `omnipost doctor --no-live --json` output (accepts list of check dicts or dict)."""
    assert proc.stdout.strip(), f"doctor --json produced empty stdout (rc={proc.returncode}, stderr={proc.stderr!r})"
    data = json.loads(proc.stdout)
    assert isinstance(data, (dict, list)) and len(data) > 0, f"Unexpected doctor JSON: {data!r}"

    if isinstance(data, list):
        assert all(isinstance(item, dict) and "check" in item and "status" in item for item in data), (
            f"Expected list of check dicts, got {data!r}"
        )
        if proc.returncode != 0:
            assert proc.returncode == 1, f"Unexpected doctor exit code {proc.returncode}: {proc.stderr!r}"
            missing_checks = {
                str(item.get("check", "")).lower()
                for item in data
                if str(item.get("status", "")).upper() == "MISSING"
            }
            assert missing_checks and missing_checks.issubset({"chrome", "dependencies"}), (
                f"Non-chrome checks failed in doctor: {data!r}"
            )
        if expected_tier is not None:
            lic_items = [item for item in data if "license" in str(item.get("check", "")).lower()]
            assert lic_items, f"Missing license check item in doctor output: {data!r}"
            lic_blob = json.dumps(lic_items).lower()
            assert expected_tier.lower() in lic_blob, (
                f"Expected tier {expected_tier!r} in license check {lic_items!r}"
            )
    else:
        if proc.returncode != 0:
            assert proc.returncode == 1, f"Unexpected doctor exit code {proc.returncode}: {proc.stderr!r}"
        if expected_tier is not None:
            lic_obj = data.get("license") if "license" in data else data
            lic_blob = json.dumps(lic_obj).lower()
            assert expected_tier.lower() in lic_blob, (
                f"Expected tier {expected_tier!r} in license section {lic_obj!r}"
            )

    return data
