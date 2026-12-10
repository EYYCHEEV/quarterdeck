# MinIO presigned storage vs disk streaming: benchmark report

Generated 2026-12-10T10:15:02Z by `apps/server/media_store/bench_minio_vs_disk.py`.
Checks passed: 49 of 49.
Environment: Python 3.14.4 on Linux x86_64,
image `cgr.dev/chainguard/minio@sha256:bdc5442177f98db42a9ea517106626709133cfd72fe2f109410b8c68f4ac32d4`.

Scope: a head-to-head of `DiskStreamingMediaBackend` and `S3PresignedMediaBackend` behind the same
reference server, against the digest-pinned Chainguard MinIO image on the loopback interface.
Loopback latency shows server-side cost only; it excludes WAN round trips to a real object store.
Sample artifacts are generated from fixed seeds and are valid containers with random payloads.

## Recommendation

Status: measured on MinIO only; not locked until the same checks pass on real Cloudflare R2.

Hybrid for Hosted mode: presigned R2 for inert media (images, video, bundles) and the qd-web disk path for HTML proofs; DiskStreamingMediaBackend alone for Local mode and as the default until R2 credentials are approved.

- qd-web signs URLs offline and never opens a socket to the object store, so a store outage cannot reach chat, cards or state routes.
- the object store cannot attach the inert CSP to HTML, so HTML previews must stay same-origin on qd-web.
- disk revokes on the next range request; a presigned URL already handed out lives until its lifetime ends, at most 60 s by default.
- R2 for 1, 20, 100 GB with up to 5M range reads a month costs 0.00, 0.15, 1.35 USD a month at today's prices.

Limits that come with the presigned path:

- qd-web cannot read uploaded bytes, so magic-byte checks and EXIF stripping run in the uploader; the store enforces only the signed SHA-256, length and content type.
- upload completion is attested by the uploader; objects are keyed per realm so a false claim reads nothing.
- qd-web cannot delete objects; removal needs an R2 lifecycle rule or a separate janitor.
- the app shell CSP must allow the store origin in img-src, media-src and connect-src; frame-src stays self.

To confirm on real R2 once credentials are approved:

- presigned PUT enforces x-amz-checksum-sha256, content-length and content-type.
- response-content-type and response-content-disposition overrides are honored and signed.
- 206 Range, 416 and expired-URL 403 behavior match MinIO.
- whether R2 sends X-Content-Type-Options: nosniff on its own (MinIO does).
- bucket CORS for Web Crypto SHA-256 verified downloads from the app origin.
- latency from the Captain's devices; loopback numbers here exclude WAN round trips.

## Upload and download latency (ms)

An upload is one request on disk and plan, store PUT and completion on the presigned path.
A download on the presigned path is the qd-web redirect plus the store GET.

| Artifact | Bytes | Operation | n | Disk p50 | Disk p95 | Disk max | Presigned p50 | Presigned p95 | Presigned max |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 200 KB PNG screenshot | 200078 | upload | 30 | 0.94 | 1.43 | 2.71 | 3.65 | 6.96 | 7.33 |
| 200 KB PNG screenshot | 200078 | download | 30 | 0.64 | 0.97 | 1.12 | 1.42 | 1.87 | 1.90 |
| 4 MB WebM video | 4194304 | upload | 12 | 4.64 | 13.11 | 13.11 | 12.74 | 14.02 | 14.02 |
| 4 MB WebM video | 4194304 | download | 12 | 2.44 | 3.14 | 3.14 | 3.60 | 6.95 | 6.95 |
| 50 KB HTML proof | 50000 | upload | 30 | 0.55 | 0.93 | 0.95 | 1.07 | 1.54 | 1.97 |
| 50 KB HTML proof | 50000 | download | 30 | 0.38 | 0.66 | 1.15 | 0.40 | 0.76 | 0.80 |
| 15 MB bundle | 15001168 | upload | 8 | 14.21 | 24.37 | 24.37 | 31.84 | 35.75 | 35.75 |
| 15 MB bundle | 15001168 | download | 8 | 7.38 | 10.49 | 10.49 | 8.83 | 19.28 | 19.28 |

HTML proofs use the qd-web disk path on both backends, so their presigned columns measure that path.

## 206 Range seeks on the 4 MB WebM (ms, 256 KiB windows)

| Pattern | n | Disk p50 | Disk p95 | Disk max | Presigned p50 | Presigned p95 | Presigned max |
| --- | --- | --- | --- | --- | --- | --- | --- |
| sequential | 10 | 0.41 | 0.87 | 0.87 | 1.99 | 2.57 | 2.57 |
| random | 10 | 0.33 | 0.47 | 0.47 | 1.76 | 2.19 | 2.19 |

## Peak memory of the qd-web reference server

Load: all latency runs, 8 concurrent 15 MB uploads and downloads, 4 concurrent 18.8 MB PNG uploads.

| Backend | Peak RSS (MiB) | Container cap (MiB) | Share of cap |
| --- | --- | --- | --- |
| disk | 103.1 | 1024 | 10.1% |
| s3-presigned | 32.8 | 1024 | 3.2% |

## Grant enforcement on 206 Range

| Case | Disk streaming | Presigned (MinIO) |
| --- | --- | --- |
| Ungranted realm | 403 at qd-web | 403 at qd-web, no URL issued |
| Foreign blob vs missing blob | identical answers: True | identical answers: True |
| New request after revocation | 403 in 0.74 ms | 403 in 0.78 ms |
| URL or stream held before revocation | in-flight stream cut after 1048576 of 15001168 bytes | answers 206 for 59.11 s more (URL was 1.0 s old, lifetime 60 s) |
| Expired presigned URL | not applicable | 403 after 4.13 s with a 5 s lifetime |
| Tampered signed override | not applicable | 403 |
| Upload of other bytes | 422 from the qd-web hash check | 400 from the store |

The disk path checks the grant on every request and again every 1 MiB inside a stream; bytes already in
kernel socket buffers still arrive. The presigned window equals the lifetime left when the grant is
revoked, so it is at most the configured lifetime (60 s default, 300 s hard cap).

## Outage behavior

| Scenario | Measured |
| --- | --- |
| Store down, state routes | all 200: True; p50 0.33 ms during vs 0.32 ms before |
| Store down, media bytes | first hop 307, then `Media storage unavailable` with retry after 5 s |
| Store down, HTML preview | 200 from qd-web |
| Store down, upload | PUT connection refused; grant lookup 404 |
| Store back after 0.35 s | retry succeeds: True |
| qd-web down, new request | connection refused |
| qd-web down, held URL | refused 59.09 s after the stop, 60.11 s after issue |
| qd-web restarted | kept grant 206, revoked grant 403 |

State routes here are the reference server's `state.db` routes. They stand in for chat and Decision
Card routes, which live in other components and share no code path with the object store.

## HTML proof safety

Required header: `Content-Security-Policy: sandbox; default-src 'none'; img-src data: blob:; style-src 'unsafe-inline'; script-src 'none'; connect-src 'none'; form-action 'none'; frame-ancestors 'self'`

| Check | Disk streaming | Presigned backend |
| --- | --- | --- |
| Preview served by | qd-web (200) | qd-web (200), upload plan `direct` |
| Exact inert CSP | True | True |
| nosniff | True | True |
| Verified original download | attachment, SHA-256 match True | attachment, SHA-256 match True |

Object store alone, HTML put straight into MinIO and read through a presigned URL:

- Content type `text/html`, CSP header `None`.
- A `response-content-security-policy` query override is honored: False.
- MinIO sends nosniff on its own: True.
- A signed attachment override is honored: True.

So HTML never gets a presigned URL. The preview stays under `frame-src 'self'` on qd-web with the header
above, and the original is an attachment that the browser verifies with Web Crypto SHA-256.

## Fleet proof policy (Decision 3A)

| Step | Disk streaming | Presigned backend |
| --- | --- | --- |
| Manifest state without opt-in | fetch_on_demand | fetch_on_demand |
| Proof list read by another realm | 403 | 403 |
| Byte upload without opt-in | 409 | 409 |
| Byte upload that leaves out the ledger | 400 | 400 |
| Byte upload by another realm for the fleet's fetch request | 403 | 403 |
| Byte upload for a Captain fetch request | 201 | 201 |
| Fetch request state | stored | stored |
| Proof state after fetch | available | available |

## Cloudflare R2 monthly cost (USD)

Prices: https://developers.cloudflare.com/r2/pricing/ (Standard storage, page dated 2026-12-08, read 2026-12-10).

- Free each month: 10 GB-month of storage, 1,000,000 Class A operations, 10,000,000 Class B operations.
- Storage above that: 0.015 per GB-month today, 0.0185 from 2027-01-01 for new subscriptions and from 2027-03-15 for existing subscriptions.
- Usage above the free amounts is billed rounded up to the next whole GB-month and the next million operations.
- Class A 4.50 per million, Class B 0.36 per million, egress 0.00 per GB.
- Uploads assume 1 MiB objects with the whole corpus written in the month.

| Storage (GB) | Range reads (Class B) | Uploads (Class A) | Billable GB | Egress | Today | 2027 |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | 50,000 | 1,024 | 0 | 0.00 | 0.00 | 0.00 |
| 20 | 500,000 | 20,480 | 10 | 0.00 | 0.15 | 0.185 |
| 100 | 5,000,000 | 102,400 | 90 | 0.00 | 1.35 | 1.665 |

## Checks

- PASS: disk: every png_screenshot download matches its SHA-256
- PASS: disk: every webm_video download matches its SHA-256
- PASS: disk: every html_proof download matches its SHA-256
- PASS: disk: every bundle download matches its SHA-256
- PASS: disk: 10 sequential range seeks answer 206 with the exact bytes
- PASS: disk: 10 random range seeks answer 206 with the exact bytes
- PASS: disk: ungranted realm range request is refused with 403
- PASS: disk: foreign blob and missing blob answers are identical
- PASS: disk: proof bytes stay on demand until the fleet opts in or the Captain fetches
- PASS: disk: a fleet cannot skip the policy by leaving out its ledger, and no other realm can settle its fetch or list its proofs
- PASS: s3-presigned: every png_screenshot download matches its SHA-256
- PASS: s3-presigned: every webm_video download matches its SHA-256
- PASS: s3-presigned: every html_proof download matches its SHA-256
- PASS: s3-presigned: every bundle download matches its SHA-256
- PASS: s3-presigned: 10 sequential range seeks answer 206 with the exact bytes
- PASS: s3-presigned: 10 random range seeks answer 206 with the exact bytes
- PASS: s3-presigned: ungranted realm range request is refused with 403
- PASS: s3-presigned: foreign blob and missing blob answers are identical
- PASS: s3-presigned: proof bytes stay on demand until the fleet opts in or the Captain fetches
- PASS: s3-presigned: a fleet cannot skip the policy by leaving out its ledger, and no other realm can settle its fetch or list its proofs
- PASS: disk: HTML preview is same-origin with the exact inert CSP and nosniff
- PASS: disk: HTML original downloads as an attachment and matches its SHA-256
- PASS: s3-presigned: HTML preview is same-origin with the exact inert CSP and nosniff
- PASS: s3-presigned: HTML original downloads as an attachment and matches its SHA-256
- PASS: s3: HTML is never given a presigned upload plan
- PASS: s3: the object store cannot attach the inert CSP to a presigned HTML response
- PASS: s3: a signed attachment override is honored by the object store
- PASS: disk: 4 concurrent 18.8 MB PNG uploads are stripped and stored
- PASS: disk: 8 concurrent 15 MB uploads and downloads round-trip
- PASS: disk: reference server peak RSS stays under the 1g cap
- PASS: s3-presigned: 8 concurrent 15 MB uploads and downloads round-trip
- PASS: s3-presigned: reference server peak RSS stays under the 1g cap
- PASS: disk: an upload that does not match its pinned SHA-256 is refused with 422
- PASS: disk: the range request after revocation is refused with 403
- PASS: disk: an in-flight download is cut after revocation
- PASS: s3: an expired presigned URL is refused with 403
- PASS: s3: a tampered response-content-type is refused with 403
- PASS: s3: a presigned PUT refuses bytes that do not match the signed SHA-256
- PASS: s3: qd-web refuses a new request for a revoked grant at once
- PASS: s3: a URL issued before revocation keeps working inside its lifetime
- PASS: s3: held URLs are refused once the 60 s lifetime ends
- PASS: s3: no new URL is issued while qd-web is down
- PASS: s3: grants survive a qd-web restart
- PASS: s3: state routes keep answering 200 while the object store is down
- PASS: s3: media bytes report Media storage unavailable
- PASS: s3: the same-origin HTML preview survives a store outage
- PASS: s3: a failed upload leaves no grant behind
- PASS: s3: download and queued upload succeed on retry after recovery
- PASS: the MinIO container is removed after the run
