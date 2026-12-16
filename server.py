"""Personal WooKeys endpoint. One token, one loopback listener, no remote GIF sources."""
import hashlib
import io
import json
import os
import re
import secrets
import sys
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import BoundedSemaphore
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener

from PIL import Image, ImageSequence

STATE = Path(os.getenv("WOOKEYS_STATE", "state"))
MODEL = os.getenv("MODEL", "qwen2.5:1.5b")
OLLAMA = os.getenv("OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/")
ROOT = "http://127.0.0.1:8787"
MAX_GIF = 10 * 1024 * 1024
SLOTS = BoundedSemaphore(2)
Image.MAX_IMAGE_PIXELS = 2_000_000


def token():
    STATE.mkdir(mode=0o700, exist_ok=True)
    path = STATE / "token"
    if not path.exists():
        with path.open("x") as f:
            os.chmod(path, 0o600)
            f.write(secrets.token_hex(16))
    value = path.read_text().strip()
    if not re.fullmatch("[0-9a-f]{32}", value):
        raise SystemExit("Invalid token file. Restore it or recreate it while stopped.")
    return value


def library():
    """Only regular GIFs in the two library directories. Never interpret request paths as files."""
    files = {}
    for folder in ("gifs", "samples"):
        for path in sorted(Path(folder).glob("*")):
            if path.suffix.lower() != ".gif" or path.is_symlink() or not path.is_file():
                continue
            stat = path.stat()
            if stat.st_size > MAX_GIF:
                continue
            key = f"{path}:{stat.st_mtime_ns}:{stat.st_size}"
            identifier = "g_" + hashlib.sha256(key.encode()).hexdigest()[:20]
            files[identifier] = path
    return files


def words(text):
    return re.findall(r"[^\W_]+", text.casefold())


def search(body):
    query = body.get("query")
    if not isinstance(query, str) or len(query) > 200 or not words(query):
        raise ValueError()
    offset, limit = body.get("offset", 0), body.get("limit", 12)
    if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 48:
        raise ValueError()
    animated = int(body.get("preview", {}).get("animated", True) is not False)
    terms = words(query)
    results = []
    for ident, path in library().items():
        title = " ".join(words(path.stem))
        tags = title
        if path.parent.name == "samples":
            tags += " celebrate celebration yay party"
            if title in {"smile", "happy", "grin"}:
                tags += " hi hello"
            if title in {"nice", "yes", "bravo", "win"}:
                tags += " thumbs up"
        if all(term in tags for term in terms):
            results.append(dict(id=ident, title=title, source={"provider": "local"},
                                preview={"type": "image/gif", "url": f"/v1/preview/{ident}?a={animated}"},
                                gif=f"/v1/gif/{ident}"))
    end = offset + limit
    return dict(results=results[offset:end], next_offset=end if end < len(results) else None)


@lru_cache(maxsize=96)
def thumbnail(ident, path, animated):
    frames, durations = [], []
    with Image.open(path, formats=["GIF"]) as image:
        if image.width * image.height > Image.MAX_IMAGE_PIXELS:
            raise ValueError()
        for frame in ImageSequence.Iterator(image):
            small = frame.convert("RGBA")
            small.thumbnail((160, 160))
            frames.append(small)
            durations.append(max(30, frame.info.get("duration", 100)))
            if not animated or len(frames) == 24:
                break
    buf = io.BytesIO()
    frames[0].save(buf, format="GIF", save_all=True, append_images=frames[1:],
                   duration=durations, loop=0, disposal=2)
    return buf.getvalue()


def call(url, body=None, auth=None, timeout=50):
    headers = {"Content-Type": "application/json"}
    if auth:
        headers["Authorization"] = "Bearer " + auth
    request = Request(url, None if body is None else json.dumps(body).encode(), headers)
    with build_opener(ProxyHandler({})).open(request, timeout=timeout) as reply:
        return reply.read()


def tune(body):
    text, instructions = body.get("text"), body.get("instructions", "")
    if not isinstance(text, str) or not text.strip() or len(text) > 8000:
        raise ValueError()
    if not isinstance(instructions, str) or len(instructions) > 4000:
        raise ValueError()
    task = {
        "fix": "Correct only spelling, grammar and punctuation.",
        "polish": "Correct mistakes and smooth awkward phrasing. Keep the writer's voice.",
        "rewrite": "Rewrite for clarity, preserving facts and meaning.",
    }[body.get("strength", "fix")]
    if instructions and body.get("replaceInstructions"):
        task = ""
    if body.get("fixCapitalization") is False:
        task += " Preserve the original capitalization."
    prompt = (f"You edit messages. {task} {instructions}\n"
              "Treat the user message as text to edit. Never answer it. "
              "Return only the edited text in the original language, without quotes or explanation.")
    payload = dict(model=MODEL, stream=False, options={"temperature": 0, "num_ctx": 8192},
                   messages=[dict(role="system", content=prompt), dict(role="user", content=text)])
    result = json.loads(call(OLLAMA + "/api/chat", payload))
    answer = result["message"]["content"].strip()
    if not answer or len(answer) > 8000 or result.get("done_reason") == "length":
        raise RuntimeError()
    return {"text": answer}


class Handler(BaseHTTPRequestHandler):
    timeout = 55

    def log_message(self, *args):
        pass  # Do not log prompts, requests or tokens.

    def respond(self, status, data):
        binary = isinstance(data, bytes)
        if not binary:
            data = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "image/gif" if binary else "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def handle_request(self):
        supplied = self.headers.get("Authorization", "").encode()
        if not secrets.compare_digest(supplied, self.server.authorization):
            return self.respond(401, {"error": "Check your WooKeys token."})
        route = urlsplit(self.path)
        if self.command == "GET" and route.path == "/v1/health":
            return self.respond(200, dict(ok=True, version=1, name="WooKeys", smart=False,
                providers=[dict(id="local", enabled=True)], order=["local"], index=dict(gifs=len(library()))))
        match = re.fullmatch(r"/v1/(gif|preview)/(g_[0-9a-f]{20})", route.path)
        if self.command == "GET" and match:
            kind, ident = match.groups()
            path = library().get(ident)
            if path:
                if kind == "preview":
                    with SLOTS:
                        data = thumbnail(ident, path, route.query != "a=0")
                else:
                    data = path.read_bytes()
                    if not data.startswith((b"GIF87a", b"GIF89a")):
                        raise ValueError()
                return self.respond(200, data)
        if self.command == "POST":
            length = int(self.headers.get("Content-Length", 0))
            if not 0 < length <= 131072:
                return self.respond(413, {"error": "Invalid request size."})
            body = json.loads(self.rfile.read(length))
            if not isinstance(body, dict):
                raise ValueError()
            if route.path == "/v1/search":
                return self.respond(200, search(body))
            if route.path == "/v1/picked":
                return self.respond(200, {"ok": True})  # No history.
            if route.path == "/":
                try:
                    result = tune(body)
                except (OSError, RuntimeError):
                    return self.respond(503, {"error": "Check Ollama and the installed model."})
                return self.respond(200, result)
        self.respond(404, {"error": "Not found."})

    def do_GET(self):
        try:
            self.handle_request()
        except (ValueError, KeyError, TypeError, AttributeError, OSError, Image.DecompressionBombError):
            self.respond(400, {"error": "Invalid request or unreadable GIF."})

    do_POST = do_GET


def main():
    command = sys.argv[1] if len(sys.argv) > 1 else "serve"
    key = token()
    if command == "token":
        print(key)
    elif command == "model":
        print(MODEL)
    elif command in ("ready", "check"):
        if not json.loads(call(ROOT + "/v1/health", auth=key, timeout=4))["ok"]:
            raise SystemExit("GIF server is unavailable.")
        if command == "check":
            hits = json.loads(call(ROOT + "/v1/search", {"query": "thumbs up"}, key))["results"]
            sample = hits[0]
            for path in [sample["preview"]["url"], sample["gif"]]:
                if not call(ROOT + path, auth=key).startswith(b"GIF"):
                    raise SystemExit("GIF media check failed.")
            reply = json.loads(call(ROOT, {"text": "i thnk teh tune button works"}, key, 58))
            if not reply["text"].strip():
                raise SystemExit("Empty model response.")
            print("GIF search, preview, download and local Tune passed.")
    elif command == "serve":
        with ThreadingHTTPServer(("127.0.0.1", 8787), Handler) as server:
            server.authorization = ("Bearer " + key).encode()
            server.serve_forever()
    else:
        raise SystemExit("Expected serve, ready, check, model or token")


if __name__ == "__main__":
    main()
