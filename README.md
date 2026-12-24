# 04 — Image Delivery Service (content-addressed storage)

An image host where the **SHA-256 of the bytes is the id**. That one choice
buys most of what a real image CDN does: identical uploads dedup to a single
stored blob, the id is a perfect strong **ETag**, and because content at an
id can never change, responses ship with `Cache-Control: immutable` and a
one-year `max-age`. Delivery supports conditional requests (`304`), byte
ranges (`206`/`416`) and `HEAD`, and a byte-bounded in-memory **LRU cache**
keeps hot images in front of the store.

Python 3 standard library only. Metadata and blobs live in SQLite (see
below); the LRU cache lives in process memory.

## Architecture

```
upload ──► POST /images ──► magic-byte sniff (PNG/JPEG/GIF/WebP)
                              │ declared type must match the bytes
                              ▼
                         SHA-256(bytes) = id
                              │
                              ▼
                    SQLite images table ── INSERT OR IGNORE
                    (id PK, type, size,      └─ rowcount 0 = dedup hit,
                     data BLOB, created_at)     bytes not stored again

fetch ──► GET /images/{id}
              ├─ If-None-Match matches id ──► 304, no body
              ├─ Range header ──► 206 slice / 416 if unsatisfiable
              └─ body from LRU hot cache ──miss──► SQLite BLOB
                        ▲ byte-capacity, evicts least-recently-used
```

**Why blobs in SQLite, not files?** For this scale it makes dedup atomic:
`INSERT OR IGNORE` on the hash primary key means ten concurrent uploads of
the same bytes produce exactly one row, with no file-write races, orphan
files, or two systems to keep consistent. The cost is real too — large
blobs bloat the database and every read copies bytes through it — which is
why production systems move blobs to object storage (see scaling section).

## The system-design lesson

- **Content addressing.** Identity = hash of content. Dedup, integrity
  checking and cache invalidation all fall out for free: a changed image is
  a *different id*, so nothing cached under an old id can ever be stale.
- **Never trust the client.** The declared `Content-Type` is checked against
  magic bytes sniffed from the payload; a PNG labelled `image/jpeg`, or
  bytes that are not a supported image at all, are rejected with `400`.
  Oversize uploads are rejected with `413` before the body is read.
- **HTTP caching done properly.** Strong `ETag` (the hash) +
  `If-None-Match` → `304`; `Cache-Control: public, max-age=31536000,
  immutable` tells browsers/CDNs never to revalidate; `Range` requests get
  exact `206` slices (including suffix/open-ended forms) and `416` with
  `Content-Range: bytes */size` when unsatisfiable.
- **Bounded hot-object cache.** The LRU is capped in *bytes*, not entries,
  because images vary in size; eviction is least-recently-used, an object
  larger than the whole cache is never admitted (it must not flush
  everything else), and `/stats` exposes hits, misses and evictions.

## API

| Method | Path | Description |
|---|---|---|
| `POST` | `/images` | Raw image body, `Content-Type: image/png\|jpeg\|gif\|webp`. `201 {"id","content_type","size","dedup":false,"url"}`; same bytes again → `200` with `"dedup":true`. `400` bad/mismatched format, `413` over 10 MiB |
| `GET` | `/images/{id}` | Image bytes with `ETag`, immutable `Cache-Control`, `Accept-Ranges`. Honours `If-None-Match` (`304`) and `Range` (`206`/`416`) |
| `HEAD` | `/images/{id}` | Same headers as `GET`, no body |
| `GET` | `/images/{id}/meta` | `{"id","content_type","size","etag","created_at"}` |
| `GET` | `/stats` | Uploads, dedup hits/saved bytes, stored objects/bytes, cache hits/misses/evictions/size |
| `GET` | `/health` | `{"status": "ok"}` |

```bash
curl -s -X POST localhost:8004/images \
  -H 'Content-Type: image/png' --data-binary @photo.png
# {"id": "9f86d081...", "content_type": "image/png", "size": 12345,
#  "dedup": false, "url": "/images/9f86d081..."}

curl -si localhost:8004/images/<id> | head -6        # ETag + immutable
curl -s -o /dev/null -w '%{http_code}\n' \
  -H 'If-None-Match: "<id>"' localhost:8004/images/<id>   # 304
curl -s -H 'Range: bytes=0-99' localhost:8004/images/<id> -o first100.bin
curl -s localhost:8004/stats
```

## Run and test

```bash
python3 app.py                 # PORT env var overrides 8004
python3 -m unittest -v         # 12 tests, no installs needed
```

Tests use tiny synthetic byte strings with valid magic headers, and cover
roundtrip delivery, dedup, format sniffing/mismatch, oversize rejection,
`304`, exact range bytes, `416`, `HEAD`/meta/`404`, LRU eviction order,
and 10 concurrent uploads of identical bytes storing one blob.

## Scaling to production (not used here)

This build is single-process by design. In production the same
content-addressed design maps directly onto: blobs in **S3-compatible
object storage** keyed by hash (dedup = `HEAD` before `PUT`), metadata in
**PostgreSQL**, delivery through a **CDN** in front of the origin (immutable
URLs make CDN caching trivially safe), and image variants (thumbnails,
WebP/AVIF transcodes) generated asynchronously by workers and stored under
derived keys. The in-memory LRU becomes the CDN edge cache; signed URLs
would gate private images. None of S3/PostgreSQL/CDN/queues are used in
this code — SQLite and in-memory structures only.
