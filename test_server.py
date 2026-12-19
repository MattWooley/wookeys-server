"""Run inside the Compose project with docker compose exec -T keyboard python - < test_server.py."""
import base64
import json
import unittest
from urllib.error import HTTPError

import server


class StarterTests(unittest.TestCase):
    def request(self, path, body=None, timeout=50):
        return server.call(server.ROOT + path, body, server.token(), timeout)

    def search(self, **body):
        body.setdefault("providers", ["folder"])  # the samples only: no network needed
        return json.loads(self.request("/v1/search", body))

    def test_authorization_is_required_for_every_route(self):
        for route, body in (("/v1/health", None), ("/v1/search", {"query": "yes"}),
                            ("/v1/preview/g_0123", None), ("/v1/gif/g_0123", None),
                            ("/v1/picked", {}), ("/", {"text": "hi"})):
            for key in (None, "wrong"):
                with self.assertRaises(HTTPError) as error:
                    server.call(server.ROOT + route, body, key)
                self.assertEqual(error.exception.code, 401)

    def test_settings_probe(self):
        health = json.loads(self.request("/v1/health"))
        self.assertEqual(health["order"], server.SOURCES)
        sources = {p["id"]: p for p in health["providers"]}
        self.assertEqual(set(sources), {"folder", "cache", "commons"})
        self.assertGreaterEqual(sources["folder"]["gifs"], 12)
        self.assertEqual(len(self.search(query="thumbs up", limit=4)["results"]), 4)

    def test_paging_and_media(self):
        first = self.search(query="celebrate", limit=6)
        second = self.search(query="celebrate", limit=6, offset=first["next_offset"])
        self.assertEqual(len({hit["id"] for hit in first["results"] + second["results"]}), 12)
        hit = first["results"][0]
        self.assertEqual(hit["source"]["provider"], "folder")
        self.assertTrue(self.request(hit["gif"]).startswith(b"GIF"))
        for animated in (True, False):
            page = self.search(query="celebrate", limit=1, preview={"animated": animated, "inline": False})
            preview = page["results"][0]["preview"]
            self.assertEqual(preview["frames"] > 1, animated)
            self.assertIn(self.request(preview["url"])[:4], (b"GIF8", b"RIFF"))
        inline = self.search(query="celebrate", limit=1)["results"][0]["preview"]
        self.assertGreater(len(base64.b64decode(inline["data"])), 100)
        self.assertEqual(self.request("/v1/picked", {"id": hit["id"]}), b"")

    def test_a_filename_finds_its_gif(self):
        hits = self.search(query="hooray")["results"]
        self.assertEqual([h["title"] for h in hits], ["hooray"])

    def test_invalid_requests(self):
        for path, body, status in [("/v1/search", {"query": "yes", "limit": -1}, 400),
                                   ("/v1/gif/../state/token", None, 404),
                                   ("/v1/resolve", {"url": "https://giphy.com/gifs/dance-abcdefgh1234"}, 400),
                                   ("/", {"text": "x" * 8001}, 400)]:
            with self.assertRaises(HTTPError, msg=path) as error:
                self.request(path, body)
            self.assertEqual(error.exception.code, status, path)


if __name__ == "__main__":
    unittest.main()
