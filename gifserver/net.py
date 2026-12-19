"""Fetching links someone else chose, safely.

The server downloads whatever a GIF source (or a pasted link) points at and hands it to ffmpeg, so every fetch:
- only speaks http and https;
- resolves the name itself and refuses it if any address is private, loopback, link-local, multicast, reserved or
  otherwise not on the public internet, then connects to that checked address (no second lookup to rebind);
- follows at most 3 redirects, checking each hop the same way;
- stops at a byte cap (25 MB by default) and an overall deadline.

Connections to the same host are kept open and reused, which saves a TLS handshake per preview.

Wikimedia's hosts get a User-Agent that names this server and how to reach whoever runs it, never a browser's, and at
most WIKIMEDIA_AT_ONCE requests at a time: their User-Agent policy and API etiquette ask for both.
"""

import gzip
import http.client
import ipaddress
import os
import re
import socket
import ssl
import threading
import time
import zlib
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlsplit

USER_AGENT = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/131.0.0.0 Safari/537.36")
MAX_BYTES = 25 * 1024 * 1024
MAX_REDIRECTS = 3
PROJECT_URL = "https://github.com/MattWooley/wookeys-server"
WIKIMEDIA_AT_ONCE = 2


class FetchError(Exception):
    """Any failure to get a link; the message is short and safe to show."""


class Refused(FetchError):
    """The link is not one this server will fetch."""


class TooLarge(FetchError):
    pass


def address_is_public(address: str) -> bool:
    ip = ipaddress.ip_address(address.split("%", 1)[0])
    if ip.version == 6:
        if ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        elif ip.sixtofour:
            ip = ip.sixtofour
        elif ip.teredo:
            return False
    return ip.is_global and not ip.is_multicast and not ip.is_reserved and not ip.is_unspecified


def is_wikimedia(host: str) -> bool:
    host = (host or "").lower().rstrip(".")
    return any(host == d or host.endswith("." + d) for d in ("wikimedia.org", "wikipedia.org", "wikidata.org"))


def wikimedia_user_agent() -> str:
    """What Wikimedia's User-Agent policy asks for: a name, a version and a way to get in touch
    (https://foundation.wikimedia.org/wiki/Policy:Wikimedia_Foundation_User-Agent_Policy). The project's page always;
    WOOKEYS_CONTACT adds the email address or web page of whoever runs this server."""
    contact = re.sub(r"[^\w@.:/+~%#?=&,-]", "", os.environ.get("WOOKEYS_CONTACT", ""))[:120]
    return f"WooKeysGifServer/1 ({PROJECT_URL}{'; ' + contact if contact else ''})"


@dataclass
class Response:
    status: int
    url: str
    headers: dict
    body: bytes = field(repr=False)

    @property
    def content_type(self) -> str:
        return self.headers.get("content-type", "").split(";")[0].strip().lower()

    def text(self) -> str:
        return self.body.decode("utf-8", "replace")


class _PinnedHTTP(http.client.HTTPConnection):
    def __init__(self, host, ip, port, timeout):
        super().__init__(host, port, timeout=timeout)
        self._ip = ip

    def connect(self):
        self.sock = socket.create_connection((self._ip, self.port), self.timeout)


class _PinnedHTTPS(http.client.HTTPSConnection):
    def __init__(self, host, ip, port, timeout, context):
        super().__init__(host, port, timeout=timeout, context=context)
        self._ip = ip

    def connect(self):
        sock = socket.create_connection((self._ip, self.port), self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


class Fetcher:
    def __init__(self, user_agent=USER_AGENT, max_bytes=MAX_BYTES, timeout=10.0, max_redirects=MAX_REDIRECTS,
                 resolver=None, allow_address=address_is_public):
        self.user_agent = user_agent
        self.max_bytes = max_bytes
        self.timeout = timeout
        self.max_redirects = max_redirects
        self.resolver = resolver or socket.getaddrinfo
        self.allow_address = allow_address
        self.context = ssl.create_default_context()
        self._pool = {}
        self._pool_lock = threading.Lock()
        self._wikimedia = threading.BoundedSemaphore(WIKIMEDIA_AT_ONCE)

    # -- addresses

    def check_url(self, url: str):
        """Raises Refused for a link this server won't fetch; returns its parts."""
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https"):
            raise Refused("only http and https links can be fetched")
        if not parts.hostname:
            raise Refused("that link has no host")
        if parts.username or parts.password:
            raise Refused("links with a user name or password can't be fetched")
        try:
            parts.port
        except ValueError:
            raise Refused("that link has a bad port")
        return parts

    def resolve(self, host: str, port: int) -> str:
        try:
            infos = self.resolver(host, port, 0, socket.SOCK_STREAM)
        except (socket.gaierror, UnicodeError, OSError):
            raise FetchError(f"couldn't find {host[:80]}")
        addresses = [info[4][0] for info in infos]
        if not addresses:
            raise FetchError(f"couldn't find {host[:80]}")
        for address in addresses:
            if not self.allow_address(address):
                raise Refused("that link points at a private or local address")
        return addresses[0]

    # -- connections

    def _connection(self, scheme, host, ip, port, timeout):
        key = (scheme, host, ip, port)
        with self._pool_lock:
            idle = self._pool.get(key)
            if idle:
                conn = idle.pop()
                conn.timeout = timeout
                if conn.sock is not None:
                    conn.sock.settimeout(timeout)
                return conn, True
        if scheme == "https":
            return _PinnedHTTPS(host, ip, port, timeout, self.context), False
        return _PinnedHTTP(host, ip, port, timeout), False

    def _release(self, key, conn):
        with self._pool_lock:
            idle = self._pool.setdefault(key, [])
            if len(idle) < 6:
                idle.append(conn)
                return
        conn.close()

    # -- fetching

    def get(self, url: str, *, max_bytes=None, timeout=None, headers=None, retries=0) -> Response:
        """GET a public http(s) link. Raises FetchError (or Refused / TooLarge) on any failure, including a status that
        isn't 2xx."""
        attempt = 0
        while True:
            try:
                if is_wikimedia(urlsplit(url).hostname):
                    with self._wikimedia:
                        return self._get(url, max_bytes or self.max_bytes, timeout or self.timeout, headers or {})
                return self._get(url, max_bytes or self.max_bytes, timeout or self.timeout, headers or {})
            except Refused:
                raise
            except TooLarge:
                raise
            except FetchError as error:
                retryable = getattr(error, "retryable", True)
                if attempt >= retries or not retryable:
                    raise
                attempt += 1
                time.sleep(0.3 * attempt)

    def _get(self, url, max_bytes, timeout, extra_headers) -> Response:
        deadline = time.monotonic() + timeout * 2
        for _ in range(self.max_redirects + 1):
            parts = self.check_url(url)
            scheme = parts.scheme
            port = parts.port or (443 if scheme == "https" else 80)
            ip = self.resolve(parts.hostname, port)
            path = parts.path or "/"
            if parts.query:
                path += "?" + parts.query
            headers = {
                "Host": parts.netloc,
                "User-Agent": wikimedia_user_agent() if is_wikimedia(parts.hostname) else self.user_agent,
                "Accept": "*/*",
                "Accept-Encoding": "gzip",
                "Accept-Language": "en-US,en;q=0.9",
                "Connection": "keep-alive",
            }
            headers.update(extra_headers)
            key = (scheme, parts.hostname, ip, port)
            response, conn, guard = self._send(key, path, headers, timeout, deadline)
            status = response.status
            if status in (301, 302, 303, 307, 308):
                guard.cancel()
                location = response.getheader("Location")
                conn.close()  # don't read a redirect's body; it could be anything
                if not location:
                    raise FetchError(f"redirect without a location from {parts.hostname[:80]}")
                url = urljoin(url, location)
                continue
            try:
                body = self._read(response, max_bytes, deadline)
            except Exception:
                conn.close()
                if guard.fired:
                    raise FetchError("the download took too long")
                raise
            finally:
                guard.cancel()
            if guard.fired:  # the shut socket can look like the end of a body sent without a length
                conn.close()
                raise FetchError("the download took too long")
            reply_headers = {k.lower(): v for k, v in response.getheaders()}
            if response.will_close:
                conn.close()
            else:
                self._release(key, conn)
            if reply_headers.get("content-encoding", "").lower() == "gzip":
                body = _gunzip(body, max_bytes)
            if not 200 <= status < 300:
                error = FetchError(f"{parts.hostname[:80]} answered {status}")
                error.status = status
                error.retryable = status >= 500 or status == 429
                raise error
            return Response(status, url, reply_headers, body)
        raise FetchError("too many redirects")

    def _send(self, key, path, headers, timeout, deadline):
        """Sends the request and reads the response's headers. Returns (response, connection, guard); the guard shuts
        the connection at `deadline` until it is cancelled, so a server that trickles bytes can't hold a request."""
        scheme, host, ip, port = key
        for fresh_try in range(2):
            conn, reused = self._connection(scheme, host, ip, port, timeout)
            guard = _Deadline(conn, deadline - time.monotonic())
            try:
                conn.request("GET", path, headers=headers)
                guard.sock = conn.sock  # a response without a length takes the socket over and clears conn.sock
                return conn.getresponse(), conn, guard
            except (http.client.RemoteDisconnected, BrokenPipeError, ConnectionResetError,
                    http.client.CannotSendRequest, http.client.ResponseNotReady) as error:
                guard.cancel()
                conn.close()
                if guard.fired:
                    raise FetchError(f"{host[:80]} took too long")
                if reused and fresh_try == 0:
                    continue  # a kept-alive connection the other end had closed: try once on a new one
                raise FetchError(f"{host[:80]}: {type(error).__name__}")
            except socket.timeout:
                guard.cancel()
                conn.close()
                raise FetchError(f"{host[:80]} took too long")
            except ssl.SSLError as error:
                guard.cancel()
                conn.close()
                if guard.fired:
                    raise FetchError(f"{host[:80]} took too long")
                raise FetchError(f"{host[:80]}: TLS failed ({error.reason or 'error'})")
            except (OSError, http.client.HTTPException) as error:
                guard.cancel()
                conn.close()
                if guard.fired:
                    raise FetchError(f"{host[:80]} took too long")
                raise FetchError(f"couldn't reach {host[:80]} ({getattr(error, 'strerror', None) or type(error).__name__})")
        raise FetchError(f"couldn't reach {host[:80]}")

    @staticmethod
    def _read(response, max_bytes, deadline) -> bytes:
        length = response.getheader("Content-Length")
        if length and length.isdigit() and int(length) > max_bytes:
            raise TooLarge(f"that file is over {max_bytes // (1024 * 1024)} MB")
        chunks, total = [], 0
        try:
            while True:
                chunk = response.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise TooLarge(f"that file is over {max_bytes // (1024 * 1024)} MB")
                if time.monotonic() > deadline:
                    raise FetchError("the download took too long")
                chunks.append(chunk)
        except (socket.timeout, TimeoutError):
            raise FetchError("the download took too long")
        except (http.client.IncompleteRead, ConnectionError) as error:
            raise FetchError(f"the download broke off ({type(error).__name__})")
        return b"".join(chunks)

    def close(self):
        with self._pool_lock:
            for conns in self._pool.values():
                for conn in conns:
                    conn.close()
            self._pool.clear()


class _Deadline:
    """Shuts a connection's socket when its time is up. Socket timeouts only bound each single read, so without this a
    server sending a byte every few seconds could hold a request (and the thread serving it) for as long as it liked."""

    def __init__(self, conn, seconds):
        self.conn = conn
        self.sock = None
        self.fired = False
        self._timer = threading.Timer(max(0.0, seconds), self._fire)
        self._timer.daemon = True
        self._timer.start()

    def _fire(self):
        self.fired = True
        sock = getattr(self.conn, "sock", None) or self.sock
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def cancel(self):
        self._timer.cancel()


def _gunzip(body: bytes, max_bytes: int) -> bytes:
    decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
    try:
        out = decompressor.decompress(body, max_bytes + 1)
    except zlib.error:
        raise FetchError("bad gzip data")
    if len(out) > max_bytes:
        raise TooLarge("that file is too big once unpacked")
    return out


def gzip_bytes(data: bytes) -> bytes:
    return gzip.compress(data, compresslevel=6, mtime=0)
