"""Wikimedia Commons: animated GIFs from the public MediaWiki API, no key. Mostly diagrams and old film, so it is not
in the default order; add it with --providers when you want it.

Wikimedia allows caching and resizing what it serves. The fetcher sends their hosts a User-Agent with a way to get in
touch (see net.py), and searches go one at a time, as their API etiquette asks. Each result's source URL is the file's
Commons page, which carries its author and licence.
"""

import json
import threading
from urllib.parse import urlencode

from . import Provider, ProviderError, candidate, rendition


class CommonsProvider(Provider):
    id = "commons"
    pages = True
    _one_at_a_time = threading.Lock()

    def search(self, phrase, limit, page=0):
        params = urlencode({
            "action": "query", "format": "json", "generator": "search", "gsrnamespace": 6,
            "gsrsearch": f"{phrase} filemime:image/gif", "gsrlimit": min(50, limit), "gsroffset": page * limit,
            "prop": "imageinfo", "iiprop": "url|size|mime", "iiurlwidth": 240,
        })
        with self._one_at_a_time:
            response = self.fetcher.get(f"https://commons.wikimedia.org/w/api.php?{params}", timeout=self.timeout,
                                        retries=1)
        try:
            pages = (json.loads(response.body).get("query") or {}).get("pages") or {}
        except json.JSONDecodeError:
            raise ProviderError("commons sent something that isn't JSON")
        results = []
        for page_info in sorted(pages.values(), key=lambda p: p.get("index", 0)):
            info = (page_info.get("imageinfo") or [{}])[0]
            if info.get("mime") != "image/gif" or not info.get("url"):
                continue
            title = page_info.get("title", "").removeprefix("File:").rsplit(".", 1)[0].replace("_", " ")
            media = {
                "gif": rendition(info["url"], info.get("width"), info.get("height"), info.get("size"), "gif"),
                "small": rendition(info.get("thumburl") or info["url"], info.get("thumbwidth") or info.get("width"),
                                   info.get("thumbheight") or info.get("height"), 0, "gif"),
            }
            results.append(candidate("commons", page_info.get("pageid") or info["url"], title=title,
                                     page_url=info.get("descriptionurl") or "", media=media, rank=len(results)))
            if len(results) >= limit:
                break
        return results
