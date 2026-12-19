"""Your own GIFs: every .gif in the folders named by WOOKEYS_GIF_FOLDERS (comma-separated), found by the words of its
filename and of an optional tags.txt beside it. No network, no key; a file dropped in is searchable at once.

tags.txt has one line per GIF, `party-parrot.gif: party bird celebrate`. Lines starting with # are comments.

Media URLs are `folder:<source id>`. The engine reads them through `read_local`, never the network, and only files the
scan found are ever served: nothing in a request becomes a path.
"""

import hashlib
import re
import threading
import time
from pathlib import Path

from . import Provider, ProviderError, candidate, rendition

SCHEME = "folder:"
MAX_BYTES = 10 * 1024 * 1024
MAX_FILES = 5000
RESCAN_SECONDS = 1.0


def words(text) -> list:
    return re.findall(r"[^\W_]+", str(text).casefold())


def read_tags(path: Path) -> dict:
    """{filename (casefolded): [words]} from a tags.txt."""
    tags = {}
    try:
        lines = path.read_text(errors="replace").splitlines()
    except OSError:
        return tags
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or ":" not in line:
            continue
        name, _, rest = line.partition(":")
        tags[name.strip().casefold()] = words(rest)
    return tags


def gif_size(path: Path):
    """(width, height) from a GIF's header, or None when the file isn't a GIF."""
    try:
        with path.open("rb") as f:
            head = f.read(10)
    except OSError:
        return None
    if len(head) < 10 or head[:6] not in (b"GIF87a", b"GIF89a"):
        return None
    return int.from_bytes(head[6:8], "little"), int.from_bytes(head[8:10], "little")


class FolderProvider(Provider):
    id = "folder"
    pages = True

    def __init__(self, folders):
        super().__init__()
        self.folders = [Path(f).expanduser() for f in folders]
        self._lock = threading.Lock()
        self._scanned_at = None
        self._entries = {}
        self._sizes = {}

    @property
    def enabled(self) -> bool:
        return any(folder.is_dir() for folder in self.folders)

    def status(self) -> dict:
        if not self.enabled:
            return {"id": self.id, "enabled": False, "reason": "GIF folder not found"}
        return {"id": self.id, "enabled": True, "gifs": len(self.entries())}

    def entries(self) -> dict:
        """{source id: entry} for every GIF in the folders, rescanned at most once a second. A file's id changes when
        it does, so an edited GIF is never served from an old cache entry."""
        with self._lock:
            now = time.monotonic()
            if self._scanned_at is not None and now - self._scanned_at < RESCAN_SECONDS:
                return self._entries
            entries, sizes = {}, {}
            for folder in self.folders:
                try:
                    paths = sorted(folder.iterdir())
                except OSError:
                    continue
                tags = read_tags(folder / "tags.txt")
                for path in paths:
                    if len(entries) >= MAX_FILES:
                        break
                    if path.suffix.lower() != ".gif" or path.is_symlink() or not path.is_file():
                        continue
                    try:
                        stat = path.stat()
                    except OSError:
                        continue
                    if not 13 <= stat.st_size <= MAX_BYTES:
                        continue
                    stamp = (str(path), stat.st_mtime_ns, stat.st_size)
                    size = self._sizes.get(stamp) or gif_size(path)
                    if not size:
                        continue
                    sizes[stamp] = size
                    source_id = hashlib.sha256(repr(stamp).encode()).hexdigest()[:20]
                    entries[source_id] = {"path": path, "title": " ".join(words(path.stem)),
                                          "tags": tags.get(path.name.casefold(), []), "width": size[0],
                                          "height": size[1], "bytes": stat.st_size}
            self._entries, self._sizes, self._scanned_at = entries, sizes, now
            return entries

    def fingerprint(self) -> str:
        """Changes whenever a GIF is added, removed or edited, so stored result lists never hide a new one."""
        return hashlib.sha256(",".join(sorted(self.entries())).encode()).hexdigest()[:16]

    def search(self, phrase, limit, page=0):
        terms = words(phrase)
        if not terms:
            return []
        entries = self.entries()
        hits = []
        for source_id, entry in entries.items():
            title = entry["title"].split()
            every = title + entry["tags"]
            if all(any(word.startswith(term) for word in every) for term in terms):
                in_title = all(any(word.startswith(term) for word in title) for term in terms)
                hits.append((0 if in_title else 1, entry["title"], source_id))
        hits.sort()
        results = []
        for _, _, source_id in hits[page * limit:(page + 1) * limit]:
            entry = entries[source_id]
            spec = rendition(SCHEME + source_id, entry["width"], entry["height"], entry["bytes"], "gif")
            results.append(candidate("folder", source_id, title=entry["title"], tags=entry["tags"],
                                     media={"gif": spec, "small": spec}, rank=len(results)))
        return results

    def read_local(self, url):
        """The bytes behind a `folder:` URL; None for any other URL."""
        if not isinstance(url, str) or not url.startswith(SCHEME):
            return None
        entry = self.entries().get(url[len(SCHEME):])
        if entry is None:
            raise ProviderError("that GIF is no longer in the folder")
        try:
            data = entry["path"].read_bytes()
        except OSError:
            raise ProviderError("couldn't read that GIF from the folder")
        if len(data) > MAX_BYTES or data[:6] not in (b"GIF87a", b"GIF89a"):
            raise ProviderError("that file isn't a GIF")
        return data
