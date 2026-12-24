"""Image delivery service: content-addressed storage + HTTP caching.

The SHA-256 of the image bytes is the id, so identical uploads dedup to one
stored blob, the id doubles as a strong ETag, and responses can be cached
forever (immutable). A byte-bounded in-memory LRU keeps hot images in front
of SQLite.

Run:  python3 app.py            # PORT env var, default 8004
Test: python3 -m unittest
"""
import hashlib
import json
import os
import re
import sqlite3
import threading
import time
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

ID_RE = re.compile(r"^[0-9a-f]{64}$")
CACHE_CONTROL = "public, max-age=31536000, immutable"


class InvalidImage(ValueError):
    pass


class TooLarge(ValueError):
    pass


def sniff(data):
    """Detect the real image type from magic bytes; None if unknown.
    The client's declared Content-Type is never trusted on its own."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


class ImageStore:
    def __init__(self, db_path="images.db", max_bytes=10 * 1024 * 1024,
                 cache_capacity_bytes=8 * 1024 * 1024):
        self.max_bytes = max_bytes
        self.cache_capacity_bytes = cache_capacity_bytes
        self._lock = threading.Lock()       # guards cache + stats
        self._cache = OrderedDict()         # id -> (content_type, bytes), LRU first
        self._cache_bytes = 0
        self.stats = {"uploads": 0, "dedup_hits": 0, "dedup_saved_bytes": 0,
                      "cache_hits": 0, "cache_misses": 0, "evictions": 0}
        self._db = sqlite3.connect(db_path, check_same_thread=False)
        self._db_lock = threading.Lock()
        with self._db_lock, self._db:
            self._db.execute(
                "CREATE TABLE IF NOT EXISTS images ("
                "id TEXT PRIMARY KEY, content_type TEXT NOT NULL, "
                "size INTEGER NOT NULL, data BLOB NOT NULL, "
                "created_at REAL NOT NULL)")

    # -- writes ---------------------------------------------------------
    def put(self, data, declared_type):
        """Store data; return (meta, dedup). Same bytes -> same id -> one blob."""
        if not data:
            raise InvalidImage("empty body")
        if len(data) > self.max_bytes:
            raise TooLarge(f"image exceeds {self.max_bytes} bytes")
        detected = sniff(data)
        if detected is None:
            raise InvalidImage("unrecognized image format (magic bytes)")
        declared = (declared_type or "").split(";")[0].strip().lower()
        if declared != detected:
            raise InvalidImage(
                f"declared {declared or 'nothing'} but bytes are {detected}")
        image_id = hashlib.sha256(data).hexdigest()
        with self._db_lock, self._db:
            # INSERT OR IGNORE + rowcount: atomic dedup even when many
            # threads upload the same bytes at the same instant.
            cur = self._db.execute(
                "INSERT OR IGNORE INTO images VALUES (?, ?, ?, ?, ?)",
                (image_id, detected, len(data), data, time.time()))
            inserted = cur.rowcount == 1
        with self._lock:
            self.stats["uploads"] += 1
            if not inserted:
                self.stats["dedup_hits"] += 1
                self.stats["dedup_saved_bytes"] += len(data)
            self._cache_put(image_id, detected, data)
        meta = {"id": image_id, "content_type": detected, "size": len(data)}
        return meta, not inserted

    # -- reads ----------------------------------------------------------
    def get(self, image_id):
        """Return (content_type, bytes) or None, via the hot-object LRU."""
        if not ID_RE.match(image_id or ""):
            return None
        with self._lock:
            hit = self._cache.get(image_id)
            if hit is not None:
                self._cache.move_to_end(image_id)
                self.stats["cache_hits"] += 1
                return hit
            self.stats["cache_misses"] += 1
        with self._db_lock:
            row = self._db.execute(
                "SELECT content_type, data FROM images WHERE id = ?",
                (image_id,)).fetchone()
        if row is None:
            return None
        result = (row[0], bytes(row[1]))
        with self._lock:
            self._cache_put(image_id, result[0], result[1])
        return result

    def meta(self, image_id):
        if not ID_RE.match(image_id or ""):
            return None
        with self._db_lock:
            row = self._db.execute(
                "SELECT content_type, size, created_at FROM images "
                "WHERE id = ?", (image_id,)).fetchone()
        if row is None:
            return None
        return {"id": image_id, "content_type": row[0], "size": row[1],
                "etag": f'"{image_id}"', "created_at": row[2]}

    def stats_snapshot(self):
        with self._db_lock:
            objects, stored = self._db.execute(
                "SELECT COUNT(*), COALESCE(SUM(size), 0) FROM images"
            ).fetchone()
        with self._lock:
            snap = dict(self.stats)
            snap.update(stored_objects=objects, stored_bytes=stored,
                        cache_objects=len(self._cache),
                        cache_bytes=self._cache_bytes,
                        cache_capacity_bytes=self.cache_capacity_bytes)
        return snap

    def _cache_put(self, image_id, content_type, data):
        """Caller holds _lock. Evict least-recently-used until it fits."""
        if len(data) > self.cache_capacity_bytes:
            return  # one huge object must not flush the whole cache
        old = self._cache.pop(image_id, None)
        if old is not None:
            self._cache_bytes -= len(old[1])
        while self._cache_bytes + len(data) > self.cache_capacity_bytes:
            _, (_, evicted) = self._cache.popitem(last=False)
            self._cache_bytes -= len(evicted)
            self.stats["evictions"] += 1
        self._cache[image_id] = (content_type, data)
        self._cache_bytes += len(data)


def parse_range(header, size):
    """Parse one HTTP byte range. Return (start, end) inclusive, or None
    if unsatisfiable/invalid. Multi-range requests are rejected."""
    if not header.startswith("bytes=") or "," in header:
        return None
    start_s, sep, end_s = header[6:].partition("-")
    if not sep:
        return None
    try:
        if start_s == "":                    # suffix: last N bytes
            count = int(end_s)
            if count <= 0:
                return None
            return max(0, size - count), size - 1
        start = int(start_s)
        end = size - 1 if end_s == "" else min(int(end_s), size - 1)
    except ValueError:
        return None
    if start < 0 or start >= size or end < start:
        return None
    return start, end


def make_handler(store):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _send_json(self, status, body, headers=None):
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            for key, value in (headers or {}).items():
                self.send_header(key, value)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)

        def _serve_image(self, image_id, head_only):
            meta = store.meta(image_id)
            if meta is None:
                return self._send_json(404, {"error": "image not found"})
            etag = meta["etag"]
            headers = {"ETag": etag, "Cache-Control": CACHE_CONTROL,
                       "Accept-Ranges": "bytes"}
            offered = [t.strip().removeprefix("W/")
                       for t in self.headers.get("If-None-Match", "").split(",")]
            if etag in offered or "*" in offered:
                self.send_response(304)
                for key, value in headers.items():
                    self.send_header(key, value)
                self.send_header("Content-Length", "0")
                return self.end_headers()
            content_type, data = store.get(image_id)
            size = len(data)
            status, chunk = 200, data
            range_header = self.headers.get("Range")
            if range_header:
                parsed = parse_range(range_header.strip(), size)
                if parsed is None:
                    return self._send_json(
                        416, {"error": "range not satisfiable"},
                        {"Content-Range": f"bytes */{size}"})
                start, end = parsed
                status, chunk = 206, data[start:end + 1]
                headers["Content-Range"] = f"bytes {start}-{end}/{size}"
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(chunk)))
            for key, value in headers.items():
                self.send_header(key, value)
            self.end_headers()
            if not head_only:
                self.wfile.write(chunk)

        def do_GET(self):
            path = urlparse(self.path).path
            if path == "/health":
                return self._send_json(200, {"status": "ok"})
            if path == "/stats":
                return self._send_json(200, store.stats_snapshot())
            if path.startswith("/images/"):
                rest = path[len("/images/"):]
                if rest.endswith("/meta"):
                    meta = store.meta(rest[:-len("/meta")])
                    if meta is None:
                        return self._send_json(404, {"error": "image not found"})
                    return self._send_json(200, meta)
                return self._serve_image(rest, head_only=False)
            return self._send_json(404, {"error": "not found"})

        def do_HEAD(self):
            path = urlparse(self.path).path
            if path.startswith("/images/"):
                return self._serve_image(path[len("/images/"):], head_only=True)
            return self._send_json(404, {"error": "not found"})

        def do_POST(self):
            if urlparse(self.path).path != "/images":
                return self._send_json(404, {"error": "not found"})
            try:
                length = int(self.headers.get("Content-Length", ""))
            except ValueError:
                return self._send_json(400, {"error": "Content-Length required"})
            if length > store.max_bytes:
                self.close_connection = True  # body left unread
                return self._send_json(
                    413, {"error": f"image exceeds {store.max_bytes} bytes"})
            data = self.rfile.read(length) if length > 0 else b""
            try:
                meta, dedup = store.put(data, self.headers.get("Content-Type"))
            except TooLarge as exc:
                return self._send_json(413, {"error": str(exc)})
            except InvalidImage as exc:
                return self._send_json(400, {"error": str(exc)})
            body = dict(meta, dedup=dedup, url=f"/images/{meta['id']}")
            return self._send_json(
                200 if dedup else 201, body,
                {"ETag": f'"{meta["id"]}"', "Location": body["url"]})

    return Handler


def make_server(port, store=None):
    return ThreadingHTTPServer(("127.0.0.1", port),
                               make_handler(store or ImageStore()))


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8004"))
    print(f"image-delivery listening on http://127.0.0.1:{port}")
    make_server(port).serve_forever()
