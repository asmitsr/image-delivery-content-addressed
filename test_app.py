import hashlib
import http.client
import json
import tempfile
import threading
import unittest

from app import ImageStore, make_server

PNG = b"\x89PNG\r\n\x1a\n"
JPEG = b"\xff\xd8\xff\xe0"
GIF = b"GIF89a"
WEBP = b"RIFF\x10\x00\x00\x00WEBP"


def png(payload=b"x" * 32):
    return PNG + payload


class ImageServiceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = ImageStore(f"{self.tmp.name}/images.db",
                                max_bytes=1024, cache_capacity_bytes=4096)
        self.server = make_server(0, self.store)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        data = resp.read()
        conn.close()
        return resp.status, dict(resp.getheaders()), data

    def upload(self, data, content_type="image/png"):
        status, headers, body = self.request(
            "POST", "/images", data, {"Content-Type": content_type})
        return status, headers, json.loads(body)

    # -- core behaviour -------------------------------------------------
    def test_upload_fetch_roundtrip(self):
        data = png(b"hello-image" * 4)
        status, headers, body = self.upload(data)
        self.assertEqual(status, 201)
        self.assertFalse(body["dedup"])
        self.assertEqual(body["id"], hashlib.sha256(data).hexdigest())
        self.assertEqual(body["size"], len(data))
        status, headers, fetched = self.request("GET", body["url"])
        self.assertEqual(status, 200)
        self.assertEqual(fetched, data)
        self.assertEqual(headers["Content-Type"], "image/png")
        self.assertEqual(headers["ETag"], f'"{body["id"]}"')
        self.assertIn("immutable", headers["Cache-Control"])
        self.assertEqual(headers["Accept-Ranges"], "bytes")

    def test_dedup_same_bytes_stored_once(self):
        data = png()
        _, _, first = self.upload(data)
        status, _, second = self.upload(data)
        self.assertEqual(status, 200)
        self.assertTrue(second["dedup"])
        self.assertEqual(second["id"], first["id"])
        stats = self.store.stats_snapshot()
        self.assertEqual(stats["stored_objects"], 1)
        self.assertEqual(stats["stored_bytes"], len(data))
        self.assertEqual(stats["dedup_hits"], 1)
        self.assertEqual(stats["dedup_saved_bytes"], len(data))

    def test_all_supported_formats_detected(self):
        cases = [(png(), "image/png"), (JPEG + b"j" * 20, "image/jpeg"),
                 (GIF + b"g" * 20, "image/gif"),
                 (WEBP + b"w" * 20, "image/webp")]
        for data, content_type in cases:
            with self.subTest(content_type=content_type):
                status, _, body = self.upload(data, content_type)
                self.assertEqual(status, 201)
                self.assertEqual(body["content_type"], content_type)

    def test_invalid_magic_rejected(self):
        status, _, body = self.upload(b"this is not an image at all......")
        self.assertEqual(status, 400)
        self.assertIn("magic", body["error"])

    def test_mismatched_declared_type_rejected(self):
        status, _, body = self.upload(png(), "image/jpeg")
        self.assertEqual(status, 400)
        self.assertIn("image/png", body["error"])

    def test_oversize_rejected(self):
        status, _, body = self.upload(png(b"y" * 2000))
        self.assertEqual(status, 413)

    def test_etag_if_none_match_304(self):
        _, _, body = self.upload(png())
        status, headers, data = self.request(
            "GET", body["url"], headers={"If-None-Match": f'"{body["id"]}"'})
        self.assertEqual(status, 304)
        self.assertEqual(data, b"")
        self.assertEqual(headers["ETag"], f'"{body["id"]}"')
        # A stale ETag gets the full body again.
        status, _, data = self.request(
            "GET", body["url"], headers={"If-None-Match": '"stale"'})
        self.assertEqual(status, 200)
        self.assertEqual(len(data), body["size"])

    def test_range_206_exact_bytes(self):
        data = png(bytes(range(64)))
        _, _, body = self.upload(data)
        status, headers, chunk = self.request(
            "GET", body["url"], headers={"Range": "bytes=10-19"})
        self.assertEqual(status, 206)
        self.assertEqual(chunk, data[10:20])
        self.assertEqual(headers["Content-Range"],
                         f"bytes 10-19/{len(data)}")
        # Suffix and open-ended forms.
        _, _, tail = self.request(
            "GET", body["url"], headers={"Range": "bytes=-5"})
        self.assertEqual(tail, data[-5:])
        _, _, rest = self.request(
            "GET", body["url"], headers={"Range": "bytes=70-"})
        self.assertEqual(rest, data[70:])

    def test_bad_range_416(self):
        _, _, body = self.upload(png())
        for bad in ("bytes=9999-10000", "bytes=20-10", "bytes=-0",
                    "items=0-5", "bytes=0-1,4-5"):
            with self.subTest(range=bad):
                status, headers, _ = self.request(
                    "GET", body["url"], headers={"Range": bad})
                self.assertEqual(status, 416)
                self.assertEqual(headers["Content-Range"],
                                 f"bytes */{body['size']}")

    def test_head_and_meta_and_404(self):
        data = png()
        _, _, body = self.upload(data)
        status, headers, payload = self.request("HEAD", body["url"])
        self.assertEqual(status, 200)
        self.assertEqual(payload, b"")
        self.assertEqual(headers["Content-Length"], str(len(data)))
        status, _, payload = self.request("GET", body["url"] + "/meta")
        meta = json.loads(payload)
        self.assertEqual(status, 200)
        self.assertEqual(meta["content_type"], "image/png")
        self.assertEqual(meta["size"], len(data))
        missing = "/images/" + "0" * 64
        self.assertEqual(self.request("GET", missing)[0], 404)
        self.assertEqual(self.request("GET", missing + "/meta")[0], 404)
        self.assertEqual(self.request("GET", "/images/not-a-hash")[0], 404)

    def test_lru_eviction_under_capacity(self):
        store = ImageStore(f"{self.tmp.name}/lru.db", max_bytes=1024,
                           cache_capacity_bytes=120)  # fits exactly three 40B
        ids = {}
        for name in "abc":
            meta, _ = store.put(png(name.encode() * 32), "image/png")
            ids[name] = meta["id"]
        store.get(ids["a"])                      # a now most-recently-used
        meta, _ = store.put(png(b"d" * 32), "image/png")
        ids["d"] = meta["id"]                    # must evict b, the LRU entry
        stats = store.stats_snapshot()
        self.assertEqual(stats["evictions"], 1)
        self.assertEqual(stats["cache_objects"], 3)
        self.assertEqual(stats["cache_bytes"], 120)
        hits, misses = stats["cache_hits"], stats["cache_misses"]
        self.assertIsNotNone(store.get(ids["a"]))   # still cached
        self.assertIsNotNone(store.get(ids["b"]))   # evicted, served from DB
        stats = store.stats_snapshot()
        self.assertEqual(stats["cache_hits"], hits + 1)
        self.assertEqual(stats["cache_misses"], misses + 1)

    def test_concurrent_same_bytes_one_blob(self):
        data = png(b"viral" * 16)
        results, lock = [], threading.Lock()

        def worker():
            status, _, body = self.upload(data)
            with lock:
                results.append((status, body["id"], body["dedup"]))

        threads = [threading.Thread(target=worker) for _ in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len({r[1] for r in results}), 1)      # one id
        self.assertEqual(sum(r[0] == 201 for r in results), 1)  # one creator
        self.assertEqual(sum(r[2] for r in results), 9)         # nine dedups
        stats = self.store.stats_snapshot()
        self.assertEqual(stats["stored_objects"], 1)
        self.assertEqual(stats["dedup_hits"], 9)
        self.assertEqual(stats["dedup_saved_bytes"], 9 * len(data))


if __name__ == "__main__":
    unittest.main()
