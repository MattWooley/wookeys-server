"""The local index as a source: GIFs this server has found before whose title, tags, caption or past queries match.
It needs no network, so it is first in the default order."""

from . import Provider


class CacheProvider(Provider):
    id = "cache"
    pages = True

    def __init__(self, store):
        super().__init__()
        self.store = store

    def status(self):
        return {"id": self.id, "enabled": True}

    def search(self, phrase, limit, page=0):
        results = []
        for rank, gif in enumerate(self.store.search_index(phrase, limit=limit, offset=page * limit)):
            gif = dict(gif)
            gif["rank"] = rank
            gif["from_cache"] = True
            results.append(gif)
        return results

    @staticmethod
    def good(gif) -> bool:
        """Counts toward 'enough' in first mode: judged well before, or picked."""
        return (gif.get("judged") or 0) >= 0.6 or (gif.get("picks") or 0) > 0
