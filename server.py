"""Personal WooKeys endpoint: Tune with a local Ollama model, and GIF search, behind one token on one loopback port.

GIF search is the WooKeys GIF server's engine (gifserver/, copied from the app's repository). Its sources, in order:
  folder   your GIFs in gifs/ plus the included samples/, found by filename and tags.txt
  cache    GIFs this server has found before
  commons  animated GIFs from Wikimedia Commons, for searches the first two can't fill
SOURCES changes the order or drops a source. With ANTHROPIC_API_KEY set, Claude rewrites each search and looks at the
candidates to rank them; without it, results come in source order.
"""
import json
import os
import re
import secrets
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener

from gifserver.api import Server, make_handler
from gifserver.engine import ApiError, Engine
from gifserver.media import Media, MediaError
from gifserver.net import Fetcher
from gifserver.providers import build as build_providers
from gifserver.store import Store
from gifserver.swarm import Swarm, make_backend
from gifserver.util import parse_size

STATE = Path(os.getenv("WOOKEYS_STATE", "state"))
DATA = Path(os.getenv("WOOKEYS_GIF_DATA", STATE / "gif-index"))
MODEL = os.getenv("MODEL", "qwen2.5:1.5b")
OLLAMA = os.getenv("OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/")
SOURCES = [s.strip().lower() for s in os.getenv("SOURCES", "folder,cache,commons").split(",") if s.strip()]
CACHE_SIZE = os.getenv("CACHE_SIZE", "1GB")
PORT = int(os.getenv("PORT", "8787"))
ROOT = f"http://127.0.0.1:{PORT}"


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


def gif_engine():
    try:
        media = Media.detect()
    except MediaError as error:
        raise SystemExit(str(error))
    store = Store(DATA, cache_bytes=parse_size(CACHE_SIZE), results_ttl=72 * 3600)
    store.prune()
    env = dict(os.environ)
    env.setdefault("WOOKEYS_GIF_FOLDERS", "gifs,samples")
    fetcher = Fetcher()
    providers = build_providers(None, fetcher, store, env)
    unknown = [s for s in SOURCES if s not in providers]
    if unknown:
        raise SystemExit(f"Unknown SOURCES: {', '.join(unknown)}. Choose from {', '.join(providers)}.")
    swarm = None
    if os.getenv("ANTHROPIC_API_KEY"):
        backend, _ = make_backend("api")
        swarm = Swarm(backend, concurrency=4)
    return Engine(store, fetcher, media, providers, SOURCES, swarm)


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


def make_starter_handler(engine, key):
    """The GIF server's handler, plus Tune: a JSON POST to / with the same token. Neither logs what you type or search."""

    class Handler(make_handler(engine, key)):
        timeout = 60  # a connection that sends nothing for a minute is closed

        def do_POST(self):
            if urlsplit(self.path).path != "/":
                return super().do_POST()
            self._read_body = False
            try:
                if not self.authorized():
                    self.drain()
                    return self.json(401, {"error": "Check your WooKeys token."})
                try:
                    body = self.body()
                    if not isinstance(body, dict):
                        raise ValueError()
                    result = tune(body)
                except (ApiError, ValueError, KeyError, TypeError, AttributeError):
                    return self.json(400, {"error": "Invalid request."})
                except (OSError, RuntimeError):
                    return self.json(503, {"error": "Check Ollama and the installed model."})
                self.json(200, result)
            finally:
                if not self._read_body and self.headers.get("Content-Length", "0").strip() not in ("", "0"):
                    self.close_connection = True

    return Handler


def housekeeping(engine):
    while True:
        time.sleep(3600)
        try:
            engine.store.prune()
            if engine.store.blob_total > engine.store.cache_bytes:
                engine.store.evict()
        except Exception as error:  # noqa: BLE001
            print(f"housekeeping: {type(error).__name__}", file=sys.stderr, flush=True)


def check(key):
    health = json.loads(call(ROOT + "/v1/health", auth=key, timeout=4))
    sources = {p["id"]: p for p in health["providers"]}
    if not sources.get("folder", {}).get("enabled"):
        raise SystemExit("The GIF folder isn't readable.")
    page = json.loads(call(ROOT + "/v1/search", {"query": "thumbs up", "limit": 4, "providers": ["folder"],
                                                 "preview": {"inline": False}}, key, 30))
    if not page["results"]:
        raise SystemExit("GIF search found nothing in the samples.")
    sample = page["results"][0]
    if call(ROOT + sample["preview"]["url"], auth=key)[:4] not in (b"GIF8", b"RIFF"):
        raise SystemExit("GIF preview check failed.")
    if not call(ROOT + sample["gif"], auth=key, timeout=30).startswith(b"GIF"):
        raise SystemExit("GIF download check failed.")
    reply = json.loads(call(ROOT, {"text": "i thnk teh tune button works"}, key, 58))
    if not reply["text"].strip():
        raise SystemExit("Empty model response.")
    on = [p["id"] for p in health["providers"] if p["id"] in health["order"] and p["enabled"]]
    print(f"GIF search, preview, download and local Tune passed. Sources: {', '.join(on)}. "
          f"Smart search: {smart_search_status()}.")


def smart_search_status():
    """Whether Anthropic accepts the key, asked with a free call that lists one model."""
    if not os.getenv("ANTHROPIC_API_KEY"):
        return "off (no Anthropic key)"
    import anthropic
    try:
        anthropic.Anthropic(max_retries=1, timeout=15).models.list(limit=1)
    except anthropic.AuthenticationError:
        return "off, because Anthropic refused the key. Run sh setup.sh --key to fix it"
    except anthropic.APIError as error:
        return f"on, but the key couldn't be checked ({type(error).__name__})"
    return "on"


def main():
    command = sys.argv[1] if len(sys.argv) > 1 else "serve"
    key = token()
    if command == "token":
        print(key)
    elif command == "model":
        print(MODEL)
    elif command == "ready":
        if not json.loads(call(ROOT + "/v1/health", auth=key, timeout=4))["ok"]:
            raise SystemExit("GIF server is unavailable.")
    elif command == "check":
        check(key)
    elif command == "serve":
        engine = gif_engine()
        threading.Thread(target=housekeeping, args=(engine,), daemon=True).start()
        server = Server(("127.0.0.1", PORT), make_starter_handler(engine, key))
        try:
            server.serve_forever()
        finally:
            server.server_close()
            engine.close()
    else:
        raise SystemExit("Expected serve, ready, check, model or token")


if __name__ == "__main__":
    main()
