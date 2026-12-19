"""GIF sources. Each one turns a short phrase into a ranked list of candidates, all in one shape:

    {"id", "provider", "source_id", "page_url", "title", "tags", "caption", "width", "height", "duration", "rank",
     "media": {name: {"url", "w", "h", "bytes", "kind"}}}

Media names: "mp4" and "gif" are full size; "gif_small" is a smaller GIF that may already fit a message; "small" is
what the judges and previews are made from (a small MP4 when the source has one); "still" is one frame.

A provider raises ProviderError (or any exception) when it fails; the engine turns that into a warning and moves on.
Adding a source is one class with `id`, `status()` and `search()`, registered in `build()`. A source whose media isn't
on the web (the folder) also answers `read_local()` for its own URLs, and `fingerprint()` when its contents change.

Sources that read websites' own pages rather than an API (`giphy_page`, `tenor_page`) are separate modules. They and
`klipy`, `giphy` and `tenor` are optional: the public WooKeys server ships without all five (export_public.py).
"""

import re

from ..util import gif_id


class ProviderError(Exception):
    pass


class Provider:
    id = "base"
    pages = False  # True when search() can return page 1, 2, ...
    timeout = 8.0

    def __init__(self, fetcher=None, env=None):
        self.fetcher = fetcher
        self.env = env or {}

    @property
    def enabled(self) -> bool:
        return True

    def status(self) -> dict:
        return {"id": self.id, "enabled": self.enabled}

    def search(self, phrase: str, limit: int, page: int = 0) -> list:
        raise NotImplementedError

    def read_local(self, url):
        """The bytes behind one of this source's own non-web media URLs, or None when the URL isn't one."""
        return None

    def fingerprint(self) -> str:
        """Changes when what the source would answer changes without its query changing (a folder gaining a GIF).
        Stored result lists are keyed by it."""
        return ""


def rendition(url, w=0, h=0, size=0, kind=None):
    if not url:
        return None
    if kind is None:
        path = url.split("?", 1)[0].lower()
        kind = next((k for k in ("gif", "mp4", "webp", "webm", "png", "jpg") if path.endswith("." + k)), "")
    return {"url": url, "w": _int(w), "h": _int(h), "bytes": _int(size), "kind": kind}


def candidate(provider, source_id, *, title="", tags=None, page_url="", caption=None, media=None, width=0,
              height=0, duration=None, rank=0):
    media = {k: v for k, v in (media or {}).items() if v}
    if not width or not height:
        for name in ("gif", "mp4", "small"):
            if name in media and media[name]["w"]:
                width, height = media[name]["w"], media[name]["h"]
                break
    return {
        "id": gif_id(provider, str(source_id)),
        "provider": provider,
        "source_id": str(source_id),
        "page_url": page_url or "",
        "title": clean_title(title),
        "tags": [str(t) for t in (tags or []) if t][:30],
        "caption": caption,
        "media": media,
        "width": _int(width),
        "height": _int(height),
        "duration": duration,
        "rank": rank,
    }


def clean_title(title) -> str:
    title = re.sub(r"\s+", " ", str(title or "")).strip()
    title = re.sub(r"\s+(GIF|Gif|gif)( by .*)?$", "", title)
    return title[:140]


def _int(value) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return 0


def url_slug(phrase: str) -> str:
    """'This is fine, dog!' -> 'this-is-fine-dog' for GIPHY and Tenor search page paths."""
    from urllib.parse import quote

    words = re.findall(r"\w+", phrase.lower())
    return quote("-".join(words)[:100], safe="-")


def build(order, fetcher, store, env) -> dict:
    """Every provider this server knows, by id. Unconfigured ones exist but report themselves disabled; the folder
    source exists only when WOOKEYS_GIF_FOLDERS names one."""
    import importlib

    from .cache import CacheProvider
    from .commons import CommonsProvider
    from .folder import FolderProvider

    providers = {"cache": CacheProvider(store)}
    # Optional modules. The public WooKeys server ships without them: GIPHY's and KLIPY's API terms don't allow a
    # server that caches, mixes or re-ranks their results without their written approval, and Tenor has no API now.
    for pid, module, name in (("klipy", "klipy", "KlipyProvider"), ("giphy", "giphy", "GiphyProvider"),
                              ("tenor", "tenor_page", "TenorProvider")):
        try:
            cls = getattr(importlib.import_module(f".{module}", __name__), name)
        except ImportError:
            continue
        providers[pid] = cls(fetcher, env)
    providers["commons"] = CommonsProvider(fetcher, env)
    folders = [f.strip() for f in (env.get("WOOKEYS_GIF_FOLDERS") or "").split(",") if f.strip()]
    if folders:
        providers["folder"] = FolderProvider(folders)
    return providers
