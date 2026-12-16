"""Run inside the Compose project with docker compose exec -T keyboard python - < test_server.py."""
import io
import json
import unittest
from urllib.error import HTTPError

from PIL import Image
import server


class StarterTests(unittest.TestCase):
    def request(self, path, body=None):
        return server.call(server.ROOT + path, body, server.token())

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
        self.assertEqual(health["order"], ["local"])
        page = json.loads(self.request("/v1/search", {"query": "thumbs up", "limit": 4}))
        self.assertEqual(len(page["results"]), 4)

    def test_paging_and_media(self):
        body = {"query": "celebrate", "limit": 6}
        first = json.loads(self.request("/v1/search", body))
        second = json.loads(self.request("/v1/search", dict(body, offset=first["next_offset"])))
        self.assertEqual(len({hit["id"] for hit in first["results"] + second["results"]}), 12)
        hit = first["results"][0]
        self.assertTrue(self.request(hit["gif"]).startswith(b"GIF"))
        for animated in (True, False):
            page = json.loads(self.request("/v1/search", dict(body, preview={"animated": animated})))
            image = Image.open(io.BytesIO(self.request(page["results"][0]["preview"]["url"])))
            self.assertEqual(image.n_frames > 1, animated)
            self.assertLessEqual(max(image.size), 160)
        self.assertTrue(json.loads(self.request("/v1/picked", {"id": hit["id"]}))["ok"])

    def test_invalid_requests(self):
        for path, body, status in [("/v1/search", {"query": "yes", "limit": -1}, 400),
                                   ("/v1/gif/../state/token", None, 404),
                                   ("/", {"text": "x" * 8001}, 400)]:
            with self.assertRaises(HTTPError) as error:
                self.request(path, body)
            self.assertEqual(error.exception.code, status)


if __name__ == "__main__":
    unittest.main()
