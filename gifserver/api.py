"""The HTTP side: every endpoint in docs/gif-search.md, on a ThreadingHTTPServer.

Queries travel in POST bodies and are never logged (unless --verbose). Every request needs the bearer token when the
server has one; the check is constant-time. A server can also, or instead, admit clients by where they come from
(`allow`): tailnet users that tailscale serve vouches for, plus direct connections to the loopback port. JSON over 1 KB is
gzipped for clients that accept it.
"""

import hmac
import ipaddress
import json
import re
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from .engine import ApiError, SearchRequest, bad_request
from .net import gzip_bytes
from .util import log, valid_id

MAX_BODY = 64 * 1024
GZIP_OVER = 1024

STATUS_CODES = {400: "bad_request", 401: "unauthorized", 403: "unauthorized", 404: "not_found", 405: "bad_request",
                413: "too_large", 500: "internal", 502: "upstream", 504: "timeout"}


def _int(value, name, low, high, default):
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise bad_request(f"{name} must be a number.")
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise bad_request(f"{name} must be a number.")
    if not low <= number <= high:
        raise bad_request(f"{name} must be {low} to {high}.")
    return number


def _bool(value, name, default):
    if value is None:
        return default
    if not isinstance(value, bool):
        raise bad_request(f"{name} must be true or false.")
    return value


def parse_search(body) -> SearchRequest:
    if not isinstance(body, dict):
        raise bad_request('Send JSON like {"query": "facepalm"}.')
    query = body.get("query")
    if not isinstance(query, str) or not query.strip():
        raise bad_request("Type something to search for.")
    if len(query) > 200:
        raise bad_request("That search is too long (200 characters at most).")
    preview = body.get("preview") or {}
    if not isinstance(preview, dict):
        raise bad_request("preview must be an object.")
    providers = body.get("providers")
    if providers is not None:
        if not isinstance(providers, list) or not all(isinstance(p, str) for p in providers) or len(providers) > 20:
            raise bad_request("providers must be a list of source ids.")
        providers = [p.strip().lower()[:40] for p in providers if p.strip()]
    mode = body.get("mode", "first")
    if mode not in ("first", "aggregate"):
        raise bad_request('mode must be "first" or "aggregate".')
    return SearchRequest(
        query=query,
        limit=_int(body.get("limit"), "limit", 1, 48, 12),
        offset=_int(body.get("offset"), "offset", 0, 2000, 0),
        width=_int(preview.get("width"), "preview.width", 64, 320, 160),
        animated=_bool(preview.get("animated"), "preview.animated", True),
        inline=_bool(preview.get("inline"), "preview.inline", True),
        providers=providers,
        mode=mode,
        smart=_bool(body.get("smart"), "smart", True),
    )


def _is_loopback(address) -> bool:
    try:
        return ipaddress.ip_address(address.split("%")[0]).is_loopback
    except ValueError:
        return False


def make_handler(engine, token="", verbose=False, allow=()):
    allowed_logins = {login.strip().lower() for login in allow if login.strip()}

    class Handler(BaseHTTPRequestHandler):
        server_version = "WooKeysGif/1"
        protocol_version = "HTTP/1.1"

        def log_message(self, format, *values):  # noqa: A002 - BaseHTTPRequestHandler's signature
            if verbose:
                super().log_message(format, *values)

        # -- answering

        def _send(self, status, body: bytes, content_type, extra=None):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            for name, value in (extra or {}).items():
                self.send_header(name, value)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def json(self, status, payload, extra=None):
            data = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode()
            headers = {"Cache-Control": "no-store", "Vary": "Accept-Encoding"}
            headers.update(extra or {})
            if len(data) > GZIP_OVER and "gzip" in self.headers.get("Accept-Encoding", "").lower():
                data = gzip_bytes(data)
                headers["Content-Encoding"] = "gzip"
            self._send(status, data, "application/json; charset=utf-8", headers)

        def error(self, status, code, message):
            self.json(status, {"error": {"code": code, "message": message}})

        def no_content(self):
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.end_headers()

        # -- requests

        def authorized(self) -> bool:
            if not token:
                return True
            sent = self.headers.get("Authorization", "")
            return hmac.compare_digest(sent.encode("utf-8", "replace"), f"Bearer {token}".encode())

        def allowed_client(self) -> bool:
            """Who may ask, by where the request came from rather than by a secret. tailscale serve names the tailnet
            user behind every request it forwards (`Tailscale-User-Login`), so a forwarded request must name one on
            the list. Anything else must be a direct connection to this port from this machine: a local process, or
            the far end of an SSH tunnel, which only someone with an SSH key could open."""
            if not allowed_logins:
                return True
            login = self.headers.get("Tailscale-User-Login", "").strip().lower()
            if login:
                return login in allowed_logins
            forwarded = self.headers.get("X-Forwarded-For") or self.headers.get("Forwarded")
            return not forwarded and _is_loopback(self.client_address[0])

        def drain(self):
            """Reads the body of a request that is being turned away, so a kept-alive connection stays in step."""
            length = self.headers.get("Content-Length", "0")
            if length.isdigit() and 0 < int(length) <= MAX_BODY:
                self.rfile.read(int(length))
                self._read_body = True

        def body(self):
            if "chunked" in self.headers.get("Transfer-Encoding", "").lower():
                raise ApiError(400, "bad_request", "Send a Content-Length.")
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                length = -1
            if length > MAX_BODY:
                raise ApiError(413, "too_large", "That request is too big.")
            if length <= 0:
                raise bad_request("Send a JSON body.")
            raw = self.rfile.read(length)
            self._read_body = True
            try:
                return json.loads(raw)
            except (json.JSONDecodeError, UnicodeDecodeError):
                raise bad_request("That isn't JSON.")

        def handle_one_request(self):
            try:
                super().handle_one_request()
            except (BrokenPipeError, ConnectionResetError):
                self.close_connection = True

        def dispatch(self, method):
            started = time.monotonic()
            self._read_body = False
            parts = urlsplit(self.path)
            path = parts.path
            query = parse_qs(parts.query)
            try:
                if not self.authorized():
                    self.drain()
                    raise ApiError(401, "unauthorized", "Bad or missing token.")
                if not self.allowed_client():
                    self.drain()
                    raise ApiError(403, "unauthorized", "This device isn't on the GIF server's list.")
                if method in ("GET", "HEAD") and path == "/v1/health":
                    return self.json(200, engine.health())
                if method == "POST" and path == "/v1/search":
                    return self.json(200, engine.search(parse_search(self.body())))
                match = re.fullmatch(r"/v1/gif/([^/]+)", path)
                if method in ("GET", "HEAD") and match:
                    return self.send_gif(match.group(1), query)
                match = re.fullmatch(r"/v1/preview/([^/]+)", path)
                if method in ("GET", "HEAD") and match:
                    return self.send_preview(match.group(1), query)
                if method == "POST" and path == "/v1/resolve":
                    body = self.body()
                    if not isinstance(body, dict):
                        raise bad_request('Send JSON like {"url": "https://..."}.')
                    preview = body.get("preview") or {}
                    if not isinstance(preview, dict):
                        raise bad_request("preview must be an object.")
                    return self.json(200, engine.resolve(
                        body.get("url"), _int(preview.get("width"), "preview.width", 64, 320, 160),
                        _bool(preview.get("animated"), "preview.animated", True),
                        _bool(preview.get("inline"), "preview.inline", True)))
                if method == "POST" and path == "/v1/picked":
                    body = self.body()
                    if not isinstance(body, dict):
                        raise bad_request('Send JSON like {"id": "g_..."}.')
                    engine.picked(body.get("id"), body.get("search_id"), body.get("query"))
                    return self.no_content()
                if path.startswith("/v1/"):
                    known = ("/v1/health", "/v1/search", "/v1/resolve", "/v1/picked")
                    if path in known or re.fullmatch(r"/v1/(gif|preview)/[^/]+", path):
                        raise ApiError(405, "bad_request", "That method isn't allowed here.")
                raise ApiError(404, "not_found", "Nothing here.")
            except ApiError as error:
                self._close_if_unread()
                self.error(error.status, error.code, error.message)
            except Exception as error:  # noqa: BLE001 - the keyboard gets a short message; the log gets the rest
                log(f"{method} {path.split('/')[2] if path.count('/') > 1 else path}: "
                    f"{type(error).__name__}: {error}")
                self._close_if_unread()
                self.error(500, "internal", "Something went wrong on the server.")
            finally:
                if verbose:
                    log(f"{method} {path} {int((time.monotonic() - started) * 1000)} ms")

        def _close_if_unread(self):
            # A body left unread would be taken for the next request on a kept-alive connection.
            if not self._read_body and self.headers.get("Content-Length", "0").strip() not in ("", "0"):
                self.close_connection = True

        def send_gif(self, gif_id, query):
            if not valid_id(gif_id):
                raise ApiError(404, "not_found", "No such GIF.")
            max_side = _int((query.get("max_side") or [None])[0], "max_side", 120, 1080, 480)
            max_bytes = _int((query.get("max_bytes") or [None])[0], "max_bytes", 100_000, 15_000_000, 3_000_000)
            path, sha = engine.gif(gif_id, max_side, max_bytes)
            etag = f'"{sha[:32]}"'
            headers = {"ETag": etag, "Cache-Control": "public, max-age=31536000, immutable"}
            if etag in [t.strip() for t in self.headers.get("If-None-Match", "").split(",")]:
                self.send_response(304)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self._send(200, path.read_bytes(), "image/gif", headers)

        def send_preview(self, gif_id, query):
            if not valid_id(gif_id):
                raise ApiError(404, "not_found", "No such GIF.")
            width = _int((query.get("w") or [None])[0], "w", 64, 320, 160)
            animated = (query.get("a") or ["1"])[0] != "0"
            preview = engine.preview(gif_id, width, animated)
            self._send(200, preview["data"], preview["type"],
                       {"Cache-Control": "public, max-age=31536000, immutable"})

        def do_GET(self):
            self.dispatch("GET")

        def do_HEAD(self):
            self.dispatch("HEAD")

        def do_POST(self):
            self.dispatch("POST")

        def do_PUT(self):
            self.dispatch("PUT")

        def do_DELETE(self):
            self.dispatch("DELETE")

    return Handler


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64


def make_server(engine, host, port, token="", verbose=False, allow=()) -> Server:
    return Server((host, port), make_handler(engine, token, verbose, allow))
