# media_store

Proof media storage for `qd-web` (Hosted) and `qd-local` (Local): screenshots, video, HTML proofs and bundles.
Runtime code is Python 3.11+ standard library only.

This is a prototype measured against MinIO. Cloudflare R2 is a recommendation, not a locked choice: see
[MINIO_BENCHMARK_REPORT.md](MINIO_BENCHMARK_REPORT.md).

## Modules

| File | What it does |
| --- | --- |
| `sigv4.py` | AWS Signature Version 4: presigned `GET`, `PUT` and `HEAD` URLs (60 s default, 300 s cap), path-style and virtual-host style, plus a small header-signing client for tools, tests and the optional stored-object check. |
| `exif_clean.py` | Magic-byte MIME sniffing, refusal of spoofed declarations and extensions, JPEG and PNG metadata stripping, and the rewrite that makes an inline HTML proof unable to open a connection. |
| `backends.py` | `MediaCatalog` (SQLite tables and grants), `DiskStreamingMediaBackend`, `S3PresignedMediaBackend`. |
| `httpd.py` | Loopback reference HTTP adapter used by the tests and the benchmark. `qd-web` mounts the same backend calls behind its own sign-in. |
| `minio_local.py` | Starts and removes the digest-pinned MinIO container on the loopback interface with runtime-generated test keys. |
| `sample_media.py` | Seeded sample artifacts for tests and the benchmark. |
| `bench_minio_vs_disk.py` | The head-to-head benchmark and report writer. |
| `vulture_whitelist.py` | Names the standard-library hooks that `httpd.py` overrides, so `vulture --min-confidence 60` stays clean. |

## Rules both backends keep

- Every read, including every `206 Range` request, is checked against `blob_grants(realm, sha256)`.
- A realm that has no grant gets the same answer for a blob that exists elsewhere and a blob that exists nowhere.
- A second realm gets a grant only by uploading the bytes itself, or when `qd-web` shares the blob to it.
- Sharing never replaces a copy the target realm already holds, so a realm that only claimed an upload cannot
  break it. Revoke the target's grant first to point it at another copy.
- Each grant keeps the content type its own realm declared. A realm never sees how another realm declared the
  same bytes.
- Fleet proof manifests sync on their own. Fleet proof bytes are accepted only when the fleet opted in
  (`fleet_media_policy`) or the Captain asked for that proof (`proof_fetches`).
- A `fleet:<ledger>` realm must name its own ledger on every upload. No other realm may name a ledger, settle a
  fetch request or read the ledger's proof list. The proof list is for that fleet and the `captain` realm.
- A fleet upload sent through `qd-web` (`POST /bot/media`, the disk path) must also pin its proof with
  `?sha256=<hex>`. Without the pin it is refused with `422 proof_not_in_manifest`.
- An upload that ends before its `Content-Length` is refused with `400 incomplete_upload` and stores nothing.
- `Content-Length` must be sent once, as ASCII digits only. Anything else is refused with
  `400 bad_content_length`.
- HTML is served only by `qd-web`, with `X-Content-Type-Options: nosniff` and the inert scripts-off
  `Content-Security-Policy`. Shown inline, every `<link>` and `<base>` tag, and every `<meta>` tag written before
  the last `http-equiv` in the file, is renamed to the empty `<wbr>` element, because WebKit opens a
  `<link rel=preconnect>` connection that no policy can stop. The length does not change, and a download gets the
  stored bytes. Anything that is not an image, a video, HTML or plain text is an attachment.
- `HEAD` is answered from the catalog with the stored type and length. It never redirects and never reaches the store.
- A media `GET` redirect and a download ticket are signed for the presigner's longest lifetime, 300 s, so seeking
  in a long video keeps working. An upload URL keeps the 60 s default.
- A plan marked `clean` for a JPEG, PNG or WebP picture is always `direct`, so the picture loses its metadata on
  the server before it is stored.
- With a `probe`, `S3PresignedMediaBackend` completes an upload only after the store reports the object with the
  planned length and SHA-256 checksum. Without one it trusts the uploader, which only ever affects that
  uploader's own realm.
- A proof named twice in one manifest keeps one `proof_manifest` row, the last one. A repeated upload plan replaces the request key held for the object, also when the new plan has none.

`qd-web` ships `backends.py`, `sigv4.py` and `exif_clean.py`, keeps the `MediaCatalog` tables in its own `state.db`, and picks the backend at start from `QD_MEDIA_BACKEND` (see `apps/server/qd-web/README.md`).

## How the two backends differ

| Topic | `DiskStreamingMediaBackend` | `S3PresignedMediaBackend` |
| --- | --- | --- |
| Upload | Streams through `qd-web` in 64 KiB chunks to a temp file. | Bot `PUT`s to a presigned URL. `qd-web` never connects to the store. |
| Checks on upload | SHA-256, magic bytes, metadata stripping, all on the server. | The store enforces the signed SHA-256, length and content type. Magic bytes and metadata stripping run in the uploader. |
| Content address | SHA-256 of the stored bytes, after stripping. A hash-pinned upload must already be stripped. | SHA-256 named by the uploader and enforced by the store. |
| Read | `200` or `206` from `qd-web`. | `307` to a presigned URL with a forced inert content type, or a forced attachment. |
| Revocation | Next request is refused. A running stream stops within 1 MiB. | New requests are refused. A URL already handed out works until its lifetime ends. |
| HTML proofs | Served by `qd-web`. | Kept on the `qd-web` disk path (2 MiB cap), never given a presigned URL. |
| Object keys | One file per SHA-256, shared by grants. | One object per realm and SHA-256, so an unverified claim cannot read another realm's bytes. |

JPEG stripping keeps one EXIF tag, Orientation, when it is not upright, so the picture still displays the right
way up. Everything else in EXIF, XMP, IPTC and comments is removed. GIF and WebP pass through unchanged.

## Checks

From the repository root:

```sh
PYTHONPATH=apps/server python3 -B -m unittest discover -s apps/server/media_store/tests -p 'test_*.py' -v
PYTHONPATH=apps/server python3 -B apps/server/media_store/bench_minio_vs_disk.py
uvx ruff==0.17.6 check apps/server/media_store
uvx ruff==0.17.6 format --check apps/server/media_store
MYPYPATH=apps/server uvx mypy==2.4.1 --strict apps/server/media_store
uvx vulture==2.16 apps/server/media_store --min-confidence 60
```

`MYPYPATH=apps/server` lets mypy find `media_store` under the repository's `explicit_package_bases` setting.

The live MinIO tests and the benchmark need Docker and a pin file that names the image. Set
`QD_MINIO_IMAGE_PIN` to its path. The image is never pulled. Without them the live tests are skipped.

The benchmark takes about six minutes, most of it waiting for a 300 s URL to expire. It writes its JSON and its
report to the system temporary folder and prints both paths. To refresh the tracked report, pass
`--report-out apps/server/media_store/MINIO_BENCHMARK_REPORT.md`. `--json-out` names the JSON file.
