from __future__ import annotations

import argparse
import contextlib
import datetime
import decimal
import hashlib
import http.client
import json
import math
import os
import pathlib
import platform
import random
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Final

from media_store import backends, exif_clean, httpd, minio_local, sample_media, sigv4

Report = dict[str, Any]

LOOPBACK: Final = "127.0.0.1"
SERVER_ROOT: Final = pathlib.Path(__file__).resolve().parents[1]
REPORT_NAME: Final = "qd-media-minio-benchmark-report.md"
JSON_NAME: Final = "qd-media-minio-benchmark.json"
BUCKET: Final = "qd-media-bench"
REALM: Final = "seat:bot-a"
CAPTAIN: Final = backends.CAPTAIN_REALM
OTHER_REALM: Final = "seat:bot-b"
LEDGER: Final = "0b7f6f0e-58a7-4f0b-9a43-3f1f6f6f2a11"
FLEET_REALM: Final = backends.fleet_realm(LEDGER)
KIB: Final = 1024
MIB: Final = KIB * KIB
CAP_KIB: Final = 1024 * KIB
WINDOW_BYTES: Final = 256 * KIB
PROBE_RANGE: Final = "bytes=0-1023"
DISK: Final = "disk"
S3: Final = "s3-presigned"
CENTS: Final = decimal.Decimal("0.01")
MILLION: Final = 1_000_000
PRICING: Final[Report] = {
    "source": (
        "https://developers.cloudflare.com/r2/pricing/ (Standard storage, page dated 2026-12-08, read 2026-12-10)"
    ),
    "free_storage_gb_month": 10,
    "free_class_a_ops": 1_000_000,
    "free_class_b_ops": 10_000_000,
    "storage_usd_per_gb_month": {"today": "0.015", "scheduled_2027": "0.0185"},
    "scheduled_2027_starts": {"new_subscriptions": "2027-01-01", "existing_subscriptions": "2027-03-15"},
    "class_a_usd_per_million": "4.50",
    "class_b_usd_per_million": "0.36",
    "egress_usd_per_gb": "0.00",
    "assumed_object_mib": 1,
}


@dataclass(frozen=True, slots=True)
class Artifact:
    name: str
    label: str
    mime: str
    uploads: int
    build: Callable[[int], bytes]


ARTIFACTS: Final = (
    Artifact("png_screenshot", "200 KB PNG screenshot", "image/png", 30, lambda seed: sample_media.png(258, 258, seed)),
    Artifact("webm_video", "4 MB WebM video", "video/webm", 12, lambda seed: sample_media.webm(4 * MIB, seed)),
    Artifact("html_proof", "50 KB HTML proof", "text/html", 30, lambda seed: sample_media.html_proof(50_000, seed)),
    Artifact("bundle", "15 MB bundle", "application/gzip", 8, lambda seed: sample_media.bundle(15_000_000, seed)),
)


class Checks:
    def __init__(self) -> None:
        self.results: list[dict[str, object]] = []

    def expect(self, name: str, passed: bool) -> bool:
        self.results.append({"name": name, "pass": passed})
        return passed

    def failures(self) -> list[str]:
        return [str(result["name"]) for result in self.results if not result["pass"]]


class Site:
    def __init__(self, name: str, root: pathlib.Path, store: Mapping[str, object] | None) -> None:
        self.name = name
        self.root = root
        self.port = 0
        self.tokens = {realm: secrets.token_hex(16) for realm in (REALM, OTHER_REALM, FLEET_REALM, CAPTAIN)}
        realms = {httpd.token_digest(token): realm for realm, token in self.tokens.items()}
        self._config = {"root": str(root), "realms": realms, "s3": store}
        self._process: subprocess.Popen[str] | None = None

    def start(self) -> None:
        process = subprocess.Popen(
            [sys.executable, "-B", "-m", "media_store.httpd"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env={"PATH": os.environ.get("PATH", ""), "PYTHONPATH": str(SERVER_ROOT)},
            text=True,
        )
        if process.stdin is None or process.stdout is None:
            raise RuntimeError("reference server pipes are missing")
        process.stdin.write(json.dumps(self._config))
        process.stdin.close()
        self._process = process
        self.port = int(json.loads(process.stdout.readline())["port"])

    def stop(self) -> None:
        if self._process is not None:
            self._process.terminate()
            self._process.wait(timeout=15)
            self._process = None

    def call(
        self,
        realm: str,
        method: str,
        path: str,
        *,
        headers: Mapping[str, str] | None = None,
        body: bytes | None = None,
    ) -> sigv4.HttpResult:
        sent = {"Authorization": f"Bearer {self.tokens[realm]}", **(headers or {})}
        return sigv4.send(method, f"http://{LOOPBACK}:{self.port}{path}", headers=sent, body=body, timeout_s=60.0)

    def catalog(self) -> backends.MediaCatalog:
        return backends.MediaCatalog(self.root / "state.db")

    def peak_rss_kib(self) -> int:
        return int(json.loads(self.call(REALM, "GET", "/captain/api/meta").body)["peakRssKib"])


def expect_status(result: sigv4.HttpResult, status: int, action: str) -> sigv4.HttpResult:
    if result.status != status:
        raise RuntimeError(f"{action} answered {result.status}, expected {status}")
    return result


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def elapsed_ms(started: float) -> float:
    return (time.perf_counter() - started) * 1000


def summary(samples: Sequence[float]) -> Report:
    ordered = sorted(samples)
    return {
        "n": len(ordered),
        "p50_ms": round(ordered[math.ceil(0.50 * len(ordered)) - 1], 2),
        "p95_ms": round(ordered[math.ceil(0.95 * len(ordered)) - 1], 2),
        "max_ms": round(ordered[-1], 2),
    }


def post_direct(site: Site, realm: str, data: bytes, mime: str, query: str = "") -> sigv4.HttpResult:
    return site.call(realm, "POST", f"/bot/media{query}", headers={"Content-Type": mime}, body=data)


def request_plan(site: Site, realm: str, sha256: str, size: int, mime: str) -> Report:
    wanted = json.dumps({"sha256": sha256, "size": size, "mime": mime}).encode()
    plan: Report = json.loads(expect_status(site.call(realm, "POST", "/bot/media/plan", body=wanted), 200, "plan").body)
    return plan


def upload(site: Site, realm: str, data: bytes, mime: str) -> str:
    sha256 = digest(data)
    plan: Report = {"mode": "direct"} if site.name == DISK else request_plan(site, realm, sha256, len(data), mime)
    if plan["mode"] == "direct":
        expect_status(post_direct(site, realm, data, mime, f"?sha256={sha256}"), 201, "direct upload")
        return sha256
    expect_status(sigv4.send("PUT", plan["url"], headers=plan["headers"], body=data, timeout_s=60.0), 200, "store PUT")
    expect_status(site.call(realm, "POST", f"/bot/media/{sha256}/complete"), 200, "upload completion")
    return sha256


def download(site: Site, realm: str, sha256: str, byte_range: str | None = None) -> sigv4.HttpResult:
    hop = site.call(
        realm, "GET", f"/captain/media/{sha256}", headers={} if byte_range is None else {"Range": byte_range}
    )
    if hop.status != 307:
        return hop
    return backends.fetch_presigned(hop.headers["location"], range_header=byte_range, timeout_s=60.0)


def held_url(site: Site, sha256: str) -> str:
    hop = expect_status(site.call(REALM, "GET", f"/captain/media/{sha256}"), 307, "redirect")
    return hop.headers["location"]


def measure_latency(site: Site, checks: Checks) -> tuple[Report, dict[str, tuple[str, bytes]]]:
    report: Report = {}
    kept: dict[str, tuple[str, bytes]] = {}
    for artifact in ARTIFACTS:
        uploads: list[float] = []
        downloads: list[float] = []
        verified = True
        for index in range(artifact.uploads):
            data = exif_clean.clean_image(artifact.build(1000 + index), artifact.mime)
            started = time.perf_counter()
            sha256 = upload(site, REALM, data, artifact.mime)
            uploads.append(elapsed_ms(started))
            started = time.perf_counter()
            fetched = download(site, REALM, sha256)
            downloads.append(elapsed_ms(started))
            verified = verified and fetched.status == 200 and digest(fetched.body) == sha256
            kept[artifact.name] = (sha256, data)
        checks.expect(f"{site.name}: every {artifact.name} download matches its SHA-256", verified)
        report[artifact.name] = {
            "bytes": len(kept[artifact.name][1]),
            "upload": summary(uploads),
            "download": summary(downloads),
        }
    return report, kept


def measure_seeks(site: Site, sha256: str, data: bytes, checks: Checks) -> Report:
    rng = random.Random(206)
    plans = {
        "sequential": [index * WINDOW_BYTES for index in range(10)],
        "random": [rng.randrange(0, len(data) - WINDOW_BYTES) for _ in range(10)],
    }
    report: Report = {"window_bytes": WINDOW_BYTES}
    for name, offsets in plans.items():
        samples: list[float] = []
        correct = True
        for offset in offsets:
            end = offset + WINDOW_BYTES - 1
            started = time.perf_counter()
            part = download(site, REALM, sha256, f"bytes={offset}-{end}")
            samples.append(elapsed_ms(started))
            wanted = f"bytes {offset}-{end}/{len(data)}"
            correct = correct and (part.status, part.headers.get("content-range")) == (206, wanted)
            correct = correct and part.body == data[offset : end + 1]
        checks.expect(f"{site.name}: 10 {name} range seeks answer 206 with the exact bytes", correct)
        report[name] = summary(samples)
    return report


def stress(site: Site, checks: Checks) -> Report:
    bundles = [sample_media.bundle(15_000_000, 5000 + index) for index in range(8)]
    pictures = [sample_media.png(2500, 2500, 7000 + index) for index in range(4)]
    with ThreadPoolExecutor(max_workers=8) as pool:
        stored = list(pool.map(lambda data: upload(site, REALM, data, "application/gzip"), bundles))
        fetched = list(pool.map(lambda sha256: digest(download(site, REALM, sha256).body), stored))
        if site.name == DISK:
            answers = list(pool.map(lambda data: post_direct(site, REALM, data, "image/png").status, pictures))
            checks.expect("disk: 4 concurrent 18.8 MB PNG uploads are stripped and stored", answers == [201] * 4)
        else:
            cleaned = [exif_clean.strip_png(picture) for picture in pictures]
            list(pool.map(lambda data: upload(site, REALM, data, "image/png"), cleaned))
    checks.expect(f"{site.name}: 8 concurrent 15 MB uploads and downloads round-trip", fetched == stored)
    peak = site.peak_rss_kib()
    checks.expect(f"{site.name}: reference server peak RSS stays under the 1g cap", peak <= CAP_KIB)
    return {
        "peak_rss_kib": peak,
        "peak_rss_mib": round(peak / KIB, 1),
        "cap_mib": CAP_KIB // KIB,
        "share_of_cap_percent": round(100 * peak / CAP_KIB, 1),
        "load": "all latency runs, 8 concurrent 15 MB uploads and downloads, 4 concurrent 18.8 MB PNG uploads",
    }


def comparable(result: sigv4.HttpResult) -> tuple[int, dict[str, str], bytes]:
    headers = {name: value for name, value in result.headers.items() if name not in ("date", "server")}
    return result.status, headers, result.body


def grant_isolation(site: Site, sha256: str, checks: Checks) -> Report:
    path = "/captain/media/{}"
    headers = {"Range": PROBE_RANGE}
    owner = site.call(REALM, "GET", path.format(sha256), headers=headers).status
    foreign = site.call(OTHER_REALM, "GET", path.format(sha256), headers=headers)
    absent = site.call(OTHER_REALM, "GET", path.format(digest(b"never uploaded")), headers=headers)
    same = comparable(foreign) == comparable(absent)
    checks.expect(f"{site.name}: ungranted realm range request is refused with 403", foreign.status == 403)
    checks.expect(f"{site.name}: foreign blob and missing blob answers are identical", same)
    return {
        "owner_first_hop_status": owner,
        "ungranted_realm_range_status": foreign.status,
        "missing_blob_range_status": absent.status,
        "foreign_and_missing_answers_identical": same,
    }


def disk_revocation(site: Site, checks: Checks) -> Report:
    catalog = site.catalog()
    try:
        pinned = post_direct(site, REALM, b"other bytes", "text/plain", f"?sha256={digest(b'pinned bytes')}").status
        first = upload(site, REALM, sample_media.bundle(15_000_000, 9001), "application/gzip")
        before = download(site, REALM, first, PROBE_RANGE).status
        started = time.perf_counter()
        catalog.revoke(REALM, first)
        after = download(site, REALM, first, PROBE_RANGE).status
        refusal_ms = round(elapsed_ms(started), 2)
        data = sample_media.bundle(15_000_000, 9002)
        second = upload(site, REALM, data, "application/gzip")
        connection = http.client.HTTPConnection(LOOPBACK, site.port, timeout=30)
        try:
            connection.request(
                "GET", f"/captain/media/{second}", headers={"Authorization": f"Bearer {site.tokens[REALM]}"}
            )
            response = connection.getresponse()
            received = len(response.read(64 * KIB))
            catalog.revoke(REALM, second)
            with contextlib.suppress(http.client.IncompleteRead):
                while chunk := response.read(64 * KIB):
                    received += len(chunk)
        finally:
            connection.close()
    finally:
        catalog.close()
    checks.expect("disk: an upload that does not match its pinned SHA-256 is refused with 422", pinned == 422)
    checks.expect("disk: the range request after revocation is refused with 403", (before, after) == (206, 403))
    checks.expect("disk: an in-flight download is cut after revocation", received < len(data))
    return {
        "upload_with_other_bytes_status": pinned,
        "range_status_before_revoke": before,
        "range_status_after_revoke": after,
        "revoke_to_refusal_ms": refusal_ms,
        "revocation_window_s": 0.0,
        "in_flight_object_bytes": len(data),
        "in_flight_bytes_received": received,
        "in_flight_recheck_bytes": backends.REVOCATION_RECHECK_BYTES,
    }


def presign_expiry(minio: minio_local.LocalMinio, checks: Checks) -> Report:
    presigner = sigv4.S3Presigner(minio.credentials, minio.endpoint(), BUCKET)
    data = sample_media.png(64, 64, 9100, metadata=False)
    key = f"bench/{digest(data)}"
    put = presigner.put(
        key, now=backends.utc_now(), sha256_hex=digest(data), size_bytes=len(data), content_type="image/png"
    )
    expect_status(sigv4.send("PUT", put.url, headers=put.headers, body=data), 200, "store PUT")
    url = presigner.get(key, now=backends.utc_now(), ttl_s=5)
    issued = time.monotonic()
    fresh = backends.fetch_presigned(url, range_header=PROBE_RANGE).status
    status = fresh
    while status == 206 and time.monotonic() - issued < 30:
        time.sleep(0.1)
        status = backends.fetch_presigned(url, range_header=PROBE_RANGE).status
    lifetime = round(time.monotonic() - issued, 2)
    signed = presigner.get(key, now=backends.utc_now(), response_content_type="image/png")
    tampered = backends.fetch_presigned(signed.replace("image%2Fpng", "text%2Fhtml")).status
    swapped = data[:-1] + bytes((data[-1] ^ 1,))
    other_bytes = sigv4.send("PUT", put.url, headers=put.headers, body=swapped).status
    checks.expect("s3: an expired presigned URL is refused with 403", (fresh, status) == (206, 403))
    checks.expect("s3: a tampered response-content-type is refused with 403", tampered == 403)
    checks.expect("s3: a presigned PUT refuses bytes that do not match the signed SHA-256", other_bytes == 400)
    return {
        "ttl_s": 5,
        "range_status_while_valid": fresh,
        "range_status_after_expiry": status,
        "observed_lifetime_s": lifetime,
        "tampered_override_status": tampered,
        "put_with_other_bytes_status": other_bytes,
    }


def poll_until_refused(urls: Mapping[str, str], deadline_s: float) -> dict[str, tuple[float, int]]:
    refused: dict[str, tuple[float, int]] = {}
    served = dict.fromkeys(urls, 0)
    deadline = time.monotonic() + deadline_s
    while len(refused) < len(urls) and time.monotonic() < deadline:
        for name, url in urls.items():
            if name in refused:
                continue
            if backends.fetch_presigned(url, range_header=PROBE_RANGE).status == 206:
                served[name] += 1
            else:
                refused[name] = (time.monotonic(), served[name])
        time.sleep(0.25)
    return refused


def held_url_windows(site: Site, checks: Checks) -> Report:
    catalog = site.catalog()
    try:
        revoked = upload(site, REALM, sample_media.webm(MIB, 9201), "video/webm")
        kept = upload(site, REALM, sample_media.webm(MIB, 9202), "video/webm")
        urls = {"revoked": held_url(site, revoked), "kept": held_url(site, kept)}
        issued = time.monotonic()
        time.sleep(1.0)
        catalog.revoke(REALM, revoked)
        revoked_at = time.monotonic()
        started = time.perf_counter()
        new_request = site.call(REALM, "GET", f"/captain/media/{revoked}", headers={"Range": PROBE_RANGE}).status
        refusal_ms = round(elapsed_ms(started), 2)
        held_status = backends.fetch_presigned(urls["revoked"], range_header=PROBE_RANGE).status
    finally:
        catalog.close()
    site.stop()
    stopped_at = time.monotonic()
    try:
        site.call(REALM, "GET", f"/captain/media/{kept}")
        new_grant = "issued"
    except OSError:
        new_grant = "connection refused"
    refused = poll_until_refused(urls, 90.0)
    site.start()
    after_restart = download(site, REALM, kept, PROBE_RANGE).status
    still_revoked = site.call(REALM, "GET", f"/captain/media/{revoked}").status
    ttl_s = sigv4.DEFAULT_TTL_S
    complete = len(refused) == 2
    revoked_window = round(refused["revoked"][0] - revoked_at, 2) if complete else -1.0
    checks.expect("s3: qd-web refuses a new request for a revoked grant at once", new_request == 403)
    checks.expect("s3: a URL issued before revocation keeps working inside its lifetime", held_status == 206)
    checks.expect("s3: held URLs are refused once the 60 s lifetime ends", complete and revoked_window <= ttl_s)
    checks.expect("s3: no new URL is issued while qd-web is down", new_grant == "connection refused")
    checks.expect("s3: grants survive a qd-web restart", (after_restart, still_revoked) == (206, 403))
    if not complete:
        return {"ttl_s": ttl_s, "completed": False}
    return {
        "ttl_s": ttl_s,
        "completed": True,
        "revoked_grant": {
            "new_request_status": new_request,
            "new_request_refusal_ms": refusal_ms,
            "held_url_status_after_revoke": held_status,
            "held_url_age_at_revoke_s": round(revoked_at - issued, 2),
            "revocation_window_s": revoked_window,
            "range_requests_served_after_issue": refused["revoked"][1],
        },
        "qd_web_down": {
            "new_request_outcome": new_grant,
            "held_url_age_at_stop_s": round(stopped_at - issued, 2),
            "held_url_refused_after_stop_s": round(refused["kept"][0] - stopped_at, 2),
            "held_url_lifetime_s": round(refused["kept"][0] - issued, 2),
            "range_requests_served_after_issue": refused["kept"][1],
            "after_restart_kept_grant_status": after_restart,
            "after_restart_revoked_grant_status": still_revoked,
        },
    }


def control_latency(site: Site) -> tuple[bool, Report]:
    samples: list[float] = []
    healthy = True
    for _ in range(20):
        for path in ("/captain/api/meta", f"/captain/api/proofs?ledger={LEDGER}"):
            started = time.perf_counter()
            healthy = site.call(CAPTAIN, "GET", path).status == 200 and healthy
            samples.append(elapsed_ms(started))
    return healthy, summary(samples)


def store_outage(
    site: Site,
    minio: minio_local.LocalMinio,
    kept: Mapping[str, tuple[str, bytes]],
    checks: Checks,
) -> Report:
    picture, html = kept["png_screenshot"][0], kept["html_proof"][0]
    pending = sample_media.webm(MIB, 9301)
    _, before = control_latency(site)
    minio.stop()
    try:
        healthy, during = control_latency(site)
        hop = site.call(REALM, "GET", f"/captain/media/{picture}")
        try:
            backends.fetch_presigned(hop.headers["location"], timeout_s=2.0)
            message, retry_after = "served", 0
        except backends.MediaUnavailableError as error:
            message, retry_after = error.message, error.retry_after_s
        preview = site.call(REALM, "GET", f"/captain/media/{html}")
        plan = request_plan(site, REALM, digest(pending), len(pending), "video/webm")
        try:
            sigv4.send("PUT", plan["url"], headers=plan["headers"], body=pending, timeout_s=2.0)
            put_outcome = "stored"
        except OSError:
            put_outcome = "connection refused"
        granted = site.call(REALM, "HEAD", f"/bot/media/{digest(pending)}").status
    finally:
        started = time.monotonic()
        minio.resume()
        recovery_s = round(time.monotonic() - started, 2)
    retried = upload(site, REALM, pending, "video/webm")
    restored = download(site, REALM, picture)
    recovered = digest(restored.body) == picture and digest(download(site, REALM, retried).body) == retried
    checks.expect("s3: state routes keep answering 200 while the object store is down", healthy)
    checks.expect("s3: media bytes report Media storage unavailable", message == backends.UNAVAILABLE_MESSAGE)
    checks.expect("s3: the same-origin HTML preview survives a store outage", preview.status == 200)
    checks.expect("s3: a failed upload leaves no grant behind", (put_outcome, granted) == ("connection refused", 404))
    checks.expect("s3: download and queued upload succeed on retry after recovery", recovered)
    return {
        "state_routes_before_ms": before,
        "state_routes_during_ms": during,
        "state_routes_all_200_during": healthy,
        "first_hop_status_during": hop.status,
        "media_fetch_outcome": message,
        "retry_after_s": retry_after,
        "html_preview_status_during": preview.status,
        "upload_put_outcome": put_outcome,
        "grant_after_failed_upload_status": granted,
        "store_restart_s": recovery_s,
        "retry_after_recovery_ok": recovered,
    }


def html_boundary(
    disk: Site,
    s3: Site,
    minio: minio_local.LocalMinio,
    kept: Mapping[str, Mapping[str, tuple[str, bytes]]],
    checks: Checks,
) -> Report:
    report: Report = {"required_csp": backends.HTML_CSP}
    for site in (disk, s3):
        sha256, data = kept[site.name]["html_proof"]
        preview = site.call(REALM, "GET", f"/captain/media/{sha256}")
        attachment = site.call(REALM, "GET", f"/captain/media/{sha256}?download=1")
        csp = preview.headers.get("content-security-policy")
        exact = (preview.status, preview.body, csp) == (200, data, backends.HTML_CSP)
        nosniff = preview.headers.get("x-content-type-options") == "nosniff"
        verified = digest(attachment.body) == sha256 and attachment.headers["content-disposition"].startswith(
            "attachment"
        )
        checks.expect(
            f"{site.name}: HTML preview is same-origin with the exact inert CSP and nosniff", exact and nosniff
        )
        checks.expect(f"{site.name}: HTML original downloads as an attachment and matches its SHA-256", verified)
        report[site.name] = {
            "preview_status": preview.status,
            "preview_content_type": preview.headers.get("content-type"),
            "csp_matches_required": csp == backends.HTML_CSP,
            "nosniff": nosniff,
            "download_disposition": attachment.headers["content-disposition"].split(";")[0],
            "download_sha256_verified": verified,
        }
    sha256, data = kept[S3]["html_proof"]
    plan = request_plan(s3, REALM, sha256, len(data), "text/html")
    presigner = sigv4.S3Presigner(minio.credentials, minio.endpoint(), BUCKET)
    put = presigner.put(
        "bench/proof.html", now=backends.utc_now(), sha256_hex=sha256, size_bytes=len(data), content_type="text/html"
    )
    expect_status(sigv4.send("PUT", put.url, headers=put.headers, body=data), 200, "store PUT")
    raw_url = sigv4.presigned_url(
        minio.credentials,
        minio.endpoint(),
        "GET",
        BUCKET,
        "bench/proof.html",
        now=backends.utc_now(),
        ttl_s=sigv4.DEFAULT_TTL_S,
        query={"response-content-security-policy": backends.HTML_CSP},
    )
    raw = backends.fetch_presigned(raw_url)
    forced = backends.fetch_presigned(
        presigner.get(
            "bench/proof.html",
            now=backends.utc_now(),
            response_content_type=exif_clean.OCTET_STREAM,
            response_content_disposition='attachment; filename="proof.html"',
        )
    )
    store_csp = raw.headers.get("content-security-policy", "")
    attachment_ok = (forced.headers["content-type"], forced.headers["content-disposition"].split(";")[0]) == (
        exif_clean.OCTET_STREAM,
        "attachment",
    )
    checks.expect("s3: HTML is never given a presigned upload plan", plan["mode"] == "direct")
    checks.expect(
        "s3: the object store cannot attach the inert CSP to a presigned HTML response", "sandbox" not in store_csp
    )
    checks.expect("s3: a signed attachment override is honored by the object store", attachment_ok)
    report["object_store_direct"] = {
        "html_upload_plan_mode": plan["mode"],
        "presigned_html_content_type": raw.headers.get("content-type"),
        "presigned_html_csp_header": store_csp or None,
        "csp_query_override_honored": "sandbox" in store_csp,
        "minio_sends_nosniff": raw.headers.get("x-content-type-options") == "nosniff",
        "forced_attachment_honored": attachment_ok,
    }
    return report


def policy_3a(site: Site, checks: Checks) -> Report:
    proof = sample_media.png(96, 96, 9400, metadata=False)
    sha256 = digest(proof)
    query = f"?sha256={sha256}&ledger={LEDGER}"
    proofs = f"/captain/api/proofs?ledger={LEDGER}"
    catalog = site.catalog()
    try:
        catalog.sync_manifest(LEDGER, [backends.ManifestEntry(sha256, len(proof), "screenshot")])
        listed = json.loads(site.call(CAPTAIN, "GET", proofs).body)["proofs"]
        outsider = site.call(REALM, "GET", proofs).status
        refused = post_direct(site, FLEET_REALM, proof, "image/png", query).status
        unnamed = post_direct(site, FLEET_REALM, proof, "image/png", f"?sha256={sha256}").status
        catalog.request_fetch(LEDGER, sha256, "bench-fetch-1")
        borrowed = post_direct(site, REALM, proof, "image/png", f"{query}&request_key=bench-fetch-1").status
        unsettled = catalog.fetch_state("bench-fetch-1")
        fetched = post_direct(site, FLEET_REALM, proof, "image/png", f"{query}&request_key=bench-fetch-1").status
        settled = catalog.fetch_state("bench-fetch-1")
        state = catalog.proof_status(LEDGER, sha256).state
    finally:
        catalog.close()
    before = str(listed[0]["state"])
    passed = (before, refused, fetched, settled, state) == ("fetch_on_demand", 409, 201, "stored", "available")
    checks.expect(f"{site.name}: proof bytes stay on demand until the fleet opts in or the Captain fetches", passed)
    checks.expect(
        f"{site.name}: a fleet cannot skip the policy by leaving out its ledger, and no other realm can settle "
        "its fetch or list its proofs",
        (unnamed, borrowed, unsettled, outsider) == (400, 403, "requested", 403),
    )
    return {
        "manifest_state_without_opt_in": before,
        "proof_list_for_another_realm_status": outsider,
        "upload_without_opt_in_status": refused,
        "upload_without_ledger_status": unnamed,
        "upload_by_another_realm_for_fetch_request_status": borrowed,
        "upload_for_fetch_request_status": fetched,
        "fetch_request_state": settled,
        "proof_state_after_fetch": state,
    }


def usd(amount: decimal.Decimal) -> str:
    return str(amount.quantize(CENTS) if amount == amount.quantize(CENTS) else amount.normalize())


def billed_units(usage: decimal.Decimal | int, free: int, unit: int = 1) -> int:
    return math.ceil(max(decimal.Decimal(usage) - free, decimal.Decimal(0)) / unit)


def billed(storage_gb: decimal.Decimal | int, class_a_ops: int, class_b_ops: int) -> tuple[int, int, int]:
    return (
        billed_units(storage_gb, int(PRICING["free_storage_gb_month"])),
        billed_units(class_a_ops, int(PRICING["free_class_a_ops"]), MILLION),
        billed_units(class_b_ops, int(PRICING["free_class_b_ops"]), MILLION),
    )


def monthly_usd(units: tuple[int, int, int], storage_rate: str) -> decimal.Decimal:
    storage_gb, class_a_millions, class_b_millions = units
    return (
        decimal.Decimal(storage_rate) * storage_gb
        + decimal.Decimal(PRICING["class_a_usd_per_million"]) * class_a_millions
        + decimal.Decimal(PRICING["class_b_usd_per_million"]) * class_b_millions
    )


def r2_cost() -> Report:
    scenarios = []
    for storage_gb, range_reads in ((1, 50_000), (20, 500_000), (100, 5_000_000)):
        class_a = storage_gb * KIB // int(PRICING["assumed_object_mib"])
        units = billed(storage_gb, class_a, range_reads)
        scenarios.append(
            {
                "storage_gb": storage_gb,
                "range_reads_class_b": range_reads,
                "uploads_class_a": class_a,
                "billable_storage_gb": units[0],
                "billable_class_a_millions": units[1],
                "billable_class_b_millions": units[2],
                "egress_usd": "0.00",
                "monthly_usd": {
                    label: usd(monthly_usd(units, rate)) for label, rate in PRICING["storage_usd_per_gb_month"].items()
                },
            }
        )
    return {"pricing": PRICING, "scenarios": scenarios}


def recommendation(cost: Report) -> Report:
    scenarios = cost["scenarios"]
    sizes = ", ".join(str(scenario["storage_gb"]) for scenario in scenarios)
    prices = ", ".join(str(scenario["monthly_usd"]["today"]) for scenario in scenarios)
    return {
        "status": "measured on MinIO only; not locked until the same checks pass on real Cloudflare R2",
        "choice": (
            "Hybrid for Hosted mode: presigned R2 for inert media (images, video, bundles) and the qd-web disk "
            "path for HTML proofs; DiskStreamingMediaBackend alone for Local mode and as the default until R2 "
            "credentials are approved"
        ),
        "why": [
            (
                "qd-web signs URLs offline and never opens a socket to the object store, so a store outage cannot "
                "reach chat, cards or state routes"
            ),
            "the object store cannot attach the inert CSP to HTML, so HTML previews must stay same-origin on qd-web",
            (
                "disk revokes on the next range request; a presigned URL already handed out lives until its "
                f"lifetime ends, at most {sigv4.DEFAULT_TTL_S} s by default"
            ),
            f"R2 for {sizes} GB with up to 5M range reads a month costs {prices} USD a month at today's prices",
        ],
        "accepted_limits_of_the_presigned_path": [
            (
                "qd-web cannot read uploaded bytes, so magic-byte checks and EXIF stripping run in the uploader; "
                "the store enforces only the signed SHA-256, length and content type"
            ),
            "upload completion is attested by the uploader; objects are keyed per realm so a false claim reads nothing",
            "qd-web cannot delete objects; removal needs an R2 lifecycle rule or a separate janitor",
            "the app shell CSP must allow the store origin in img-src, media-src and connect-src; frame-src stays self",
        ],
        "confirm_on_real_r2": [
            "presigned PUT enforces x-amz-checksum-sha256, content-length and content-type",
            "response-content-type and response-content-disposition overrides are honored and signed",
            "206 Range, 416 and expired-URL 403 behavior match MinIO",
            "whether R2 sends X-Content-Type-Options: nosniff on its own (MinIO does)",
            "bucket CORS for Web Crypto SHA-256 verified downloads from the app origin",
            "latency from the Captain's devices; loopback numbers here exclude WAN round trips",
        ],
    }


def row(*cells: object) -> str:
    return "| " + " | ".join(str(cell) for cell in cells) + " |"


def table(header: Sequence[str], rows: Iterable[Sequence[object]]) -> list[str]:
    return [row(*header), row(*("---" for _ in header)), *(row(*cells) for cells in rows), ""]


def bullets(items: Iterable[str]) -> list[str]:
    return [*(f"- {item}." for item in items), ""]


def stat_cells(stats: Report) -> tuple[str, str, str]:
    return f"{stats['p50_ms']:.2f}", f"{stats['p95_ms']:.2f}", f"{stats['max_ms']:.2f}"


def render_summary(report: Report) -> list[str]:
    advice, checks = report["recommendation"], report["checks"]
    passed = sum(1 for check in checks if check["pass"])
    return [
        "# MinIO presigned storage vs disk streaming: benchmark report",
        "",
        f"Generated {report['generated_at']} by `apps/server/media_store/bench_minio_vs_disk.py`.",
        f"Checks passed: {passed} of {len(checks)}.",
        f"Environment: Python {report['environment']['python']} on {report['environment']['platform']},",
        f"image `{report['environment']['minio_image']}`.",
        "",
        "Scope: a head-to-head of `DiskStreamingMediaBackend` and `S3PresignedMediaBackend` behind the same",
        "reference server, against the digest-pinned Chainguard MinIO image on the loopback interface.",
        "Loopback latency shows server-side cost only; it excludes WAN round trips to a real object store.",
        "Sample artifacts are generated from fixed seeds and are valid containers with random payloads.",
        "",
        "## Recommendation",
        "",
        f"Status: {advice['status']}.",
        "",
        f"{advice['choice']}.",
        "",
        *bullets(advice["why"]),
        "Limits that come with the presigned path:",
        "",
        *bullets(advice["accepted_limits_of_the_presigned_path"]),
        "To confirm on real R2 once credentials are approved:",
        "",
        *bullets(advice["confirm_on_real_r2"]),
    ]


def render_latency(report: Report) -> list[str]:
    latency, seeks = report["latency_ms"], report["range_seeks_ms"]
    columns = [f"{side} {span}" for side in ("Disk", "Presigned") for span in ("p50", "p95", "max")]
    transfers = []
    for artifact in ARTIFACTS:
        for operation in ("upload", "download"):
            disk, remote = latency[DISK][artifact.name][operation], latency[S3][artifact.name][operation]
            size = latency[DISK][artifact.name]["bytes"]
            transfers.append((artifact.label, size, operation, disk["n"], *stat_cells(disk), *stat_cells(remote)))
    patterns = [
        (pattern, seeks[DISK][pattern]["n"], *stat_cells(seeks[DISK][pattern]), *stat_cells(seeks[S3][pattern]))
        for pattern in ("sequential", "random")
    ]
    return [
        "## Upload and download latency (ms)",
        "",
        "An upload is one request on disk and plan, store PUT and completion on the presigned path.",
        "A download on the presigned path is the qd-web redirect plus the store GET.",
        "",
        *table(("Artifact", "Bytes", "Operation", "n", *columns), transfers),
        "HTML proofs use the qd-web disk path on both backends, so their presigned columns measure that path.",
        "",
        "## 206 Range seeks on the 4 MB WebM (ms, 256 KiB windows)",
        "",
        *table(("Pattern", "n", *columns), patterns),
    ]


def render_memory(report: Report) -> list[str]:
    rss = report["peak_rss"]
    rows = [
        (name, rss[name]["peak_rss_mib"], rss[name]["cap_mib"], f"{rss[name]['share_of_cap_percent']}%")
        for name in (DISK, S3)
    ]
    return [
        "## Peak memory of the qd-web reference server",
        "",
        f"Load: {rss[DISK]['load']}.",
        "",
        *table(("Backend", "Peak RSS (MiB)", "Container cap (MiB)", "Share of cap"), rows),
    ]


def render_grants(report: Report) -> list[str]:
    disk, remote = report["grant_enforcement"][DISK], report["grant_enforcement"][S3]
    cut, expiry, windows = disk["revocation"], remote["expiry"], remote["held_urls"]
    held = windows.get("revoked_grant", {})
    stream = f"in-flight stream cut after {cut['in_flight_bytes_received']} of {cut['in_flight_object_bytes']} bytes"
    window = (
        f"answers 206 for {held.get('revocation_window_s')} s more "
        f"(URL was {held.get('held_url_age_at_revoke_s')} s old, lifetime {windows['ttl_s']} s)"
    )
    expired = (
        f"{expiry['range_status_after_expiry']} after {expiry['observed_lifetime_s']} s "
        f"with a {expiry['ttl_s']} s lifetime"
    )
    rows = [
        (
            "Ungranted realm",
            f"{disk['isolation']['ungranted_realm_range_status']} at qd-web",
            f"{remote['isolation']['ungranted_realm_range_status']} at qd-web, no URL issued",
        ),
        (
            "Foreign blob vs missing blob",
            f"identical answers: {disk['isolation']['foreign_and_missing_answers_identical']}",
            f"identical answers: {remote['isolation']['foreign_and_missing_answers_identical']}",
        ),
        (
            "New request after revocation",
            f"{cut['range_status_after_revoke']} in {cut['revoke_to_refusal_ms']} ms",
            f"{held.get('new_request_status')} in {held.get('new_request_refusal_ms')} ms",
        ),
        ("URL or stream held before revocation", stream, window),
        ("Expired presigned URL", "not applicable", expired),
        ("Tampered signed override", "not applicable", expiry["tampered_override_status"]),
        (
            "Upload of other bytes",
            f"{cut['upload_with_other_bytes_status']} from the qd-web hash check",
            f"{expiry['put_with_other_bytes_status']} from the store",
        ),
    ]
    return [
        "## Grant enforcement on 206 Range",
        "",
        *table(("Case", "Disk streaming", "Presigned (MinIO)"), rows),
        "The disk path checks the grant on every request and again every 1 MiB inside a stream; bytes already in",
        "kernel socket buffers still arrive. The presigned window equals the lifetime left when the grant is",
        "revoked, so it is at most the configured lifetime (60 s default, 300 s hard cap).",
        "",
    ]


def render_outage(report: Report) -> list[str]:
    store = report["outage"]["store_down"]
    down = report["grant_enforcement"][S3]["held_urls"].get("qd_web_down", {})
    routes = (
        f"all 200: {store['state_routes_all_200_during']}; p50 {store['state_routes_during_ms']['p50_ms']} ms "
        f"during vs {store['state_routes_before_ms']['p50_ms']} ms before"
    )
    media = (
        f"first hop {store['first_hop_status_during']}, then `{store['media_fetch_outcome']}` "
        f"with retry after {store['retry_after_s']} s"
    )
    held = (
        f"refused {down.get('held_url_refused_after_stop_s')} s after the stop, "
        f"{down.get('held_url_lifetime_s')} s after issue"
    )
    restarted = (
        f"kept grant {down.get('after_restart_kept_grant_status')}, "
        f"revoked grant {down.get('after_restart_revoked_grant_status')}"
    )
    upload_outcome = f"PUT {store['upload_put_outcome']}; grant lookup {store['grant_after_failed_upload_status']}"
    rows = [
        ("Store down, state routes", routes),
        ("Store down, media bytes", media),
        ("Store down, HTML preview", f"{store['html_preview_status_during']} from qd-web"),
        ("Store down, upload", upload_outcome),
        (f"Store back after {store['store_restart_s']} s", f"retry succeeds: {store['retry_after_recovery_ok']}"),
        ("qd-web down, new request", down.get("new_request_outcome")),
        ("qd-web down, held URL", held),
        ("qd-web restarted", restarted),
    ]
    return [
        "## Outage behavior",
        "",
        *table(("Scenario", "Measured"), rows),
        "State routes here are the reference server's `state.db` routes. They stand in for chat and Decision",
        "Card routes, which live in other components and share no code path with the object store.",
        "",
    ]


def render_html(report: Report) -> list[str]:
    html = report["html_proof"]
    disk, remote, store = html[DISK], html[S3], html["object_store_direct"]
    rows = [
        (
            "Preview served by",
            f"qd-web ({disk['preview_status']})",
            f"qd-web ({remote['preview_status']}), upload plan `{store['html_upload_plan_mode']}`",
        ),
        ("Exact inert CSP", disk["csp_matches_required"], remote["csp_matches_required"]),
        ("nosniff", disk["nosniff"], remote["nosniff"]),
        (
            "Verified original download",
            f"{disk['download_disposition']}, SHA-256 match {disk['download_sha256_verified']}",
            f"{remote['download_disposition']}, SHA-256 match {remote['download_sha256_verified']}",
        ),
    ]
    alone = (
        f"Content type `{store['presigned_html_content_type']}`, CSP header `{store['presigned_html_csp_header']}`",
        f"A `response-content-security-policy` query override is honored: {store['csp_query_override_honored']}",
        f"MinIO sends nosniff on its own: {store['minio_sends_nosniff']}",
        f"A signed attachment override is honored: {store['forced_attachment_honored']}",
    )
    return [
        "## HTML proof safety",
        "",
        f"Required header: `Content-Security-Policy: {html['required_csp']}`",
        "",
        *table(("Check", "Disk streaming", "Presigned backend"), rows),
        "Object store alone, HTML put straight into MinIO and read through a presigned URL:",
        "",
        *bullets(alone),
        "So HTML never gets a presigned URL. The preview stays under `frame-src 'self'` on qd-web with the header",
        "above, and the original is an attachment that the browser verifies with Web Crypto SHA-256.",
        "",
    ]


def render_policy(report: Report) -> list[str]:
    policy = report["policy_3a"]
    steps = (
        ("Manifest state without opt-in", "manifest_state_without_opt_in"),
        ("Proof list read by another realm", "proof_list_for_another_realm_status"),
        ("Byte upload without opt-in", "upload_without_opt_in_status"),
        ("Byte upload that leaves out the ledger", "upload_without_ledger_status"),
        (
            "Byte upload by another realm for the fleet's fetch request",
            "upload_by_another_realm_for_fetch_request_status",
        ),
        ("Byte upload for a Captain fetch request", "upload_for_fetch_request_status"),
        ("Fetch request state", "fetch_request_state"),
        ("Proof state after fetch", "proof_state_after_fetch"),
    )
    rows = [(label, policy[DISK][key], policy[S3][key]) for label, key in steps]
    return [
        "## Fleet proof policy (Decision 3A)",
        "",
        *table(("Step", "Disk streaming", "Presigned backend"), rows),
    ]


def render_cost(report: Report) -> list[str]:
    pricing = report["r2_cost"]["pricing"]
    rates, starts = pricing["storage_usd_per_gb_month"], pricing["scheduled_2027_starts"]
    header = ("Storage (GB)", "Range reads (Class B)", "Uploads (Class A)", "Billable GB", "Egress", "Today", "2027")
    free = (
        f"Free each month: {pricing['free_storage_gb_month']} GB-month of storage, "
        f"{pricing['free_class_a_ops']:,} Class A operations, {pricing['free_class_b_ops']:,} Class B operations"
    )
    operations = (
        f"Class A {pricing['class_a_usd_per_million']} per million, Class B {pricing['class_b_usd_per_million']} "
        f"per million, egress {pricing['egress_usd_per_gb']} per GB"
    )
    terms = (
        free,
        (
            f"Storage above that: {rates['today']} per GB-month today, {rates['scheduled_2027']} from "
            f"{starts['new_subscriptions']} for new subscriptions and from {starts['existing_subscriptions']} for "
            "existing subscriptions"
        ),
        "Usage above the free amounts is billed rounded up to the next whole GB-month and the next million operations",
        operations,
        f"Uploads assume {pricing['assumed_object_mib']} MiB objects with the whole corpus written in the month",
    )
    rows = [
        (
            scenario["storage_gb"],
            f"{scenario['range_reads_class_b']:,}",
            f"{scenario['uploads_class_a']:,}",
            scenario["billable_storage_gb"],
            scenario["egress_usd"],
            scenario["monthly_usd"]["today"],
            scenario["monthly_usd"]["scheduled_2027"],
        )
        for scenario in report["r2_cost"]["scenarios"]
    ]
    return [
        "## Cloudflare R2 monthly cost (USD)",
        "",
        f"Prices: {pricing['source']}.",
        "",
        *bullets(terms),
        *table(header, rows),
    ]


def render(report: Report) -> str:
    sections = (
        render_summary,
        render_latency,
        render_memory,
        render_grants,
        render_outage,
        render_html,
        render_policy,
        render_cost,
    )
    lines = [line for section in sections for line in section(report)]
    lines += ["## Checks", ""]
    lines += [f"- {'PASS' if check['pass'] else 'FAIL'}: {check['name']}" for check in report["checks"]]
    return "\n".join(lines) + "\n"


def run(minio: minio_local.LocalMinio, root: pathlib.Path, checks: Checks) -> Report:
    expect_status(minio.client().create_bucket(BUCKET), 200, "bucket creation")
    store = {
        "scheme": "http",
        "authority": f"{LOOPBACK}:{minio.port}",
        "region": minio_local.REGION,
        "bucket": BUCKET,
        "access_key_id": minio.credentials.access_key_id,
        "secret_access_key": minio.credentials.secret_access_key,
        "ttl_s": sigv4.DEFAULT_TTL_S,
    }
    sites = {DISK: Site(DISK, root / DISK, None), S3: Site(S3, root / S3, store)}
    latency: Report = {}
    seeks: Report = {}
    rss: Report = {}
    policy: Report = {}
    grants: Report = {DISK: {}, S3: {}}
    kept: dict[str, dict[str, tuple[str, bytes]]] = {}
    try:
        for site in sites.values():
            site.start()
        for name, site in sites.items():
            latency[name], kept[name] = measure_latency(site, checks)
            seeks[name] = measure_seeks(site, *kept[name]["webm_video"], checks)
            grants[name]["isolation"] = grant_isolation(site, kept[name]["webm_video"][0], checks)
            policy[name] = policy_3a(site, checks)
        html = html_boundary(sites[DISK], sites[S3], minio, kept, checks)
        for name, site in sites.items():
            rss[name] = stress(site, checks)
        grants[DISK]["revocation"] = disk_revocation(sites[DISK], checks)
        grants[S3]["expiry"] = presign_expiry(minio, checks)
        grants[S3]["held_urls"] = held_url_windows(sites[S3], checks)
        outage = {"store_down": store_outage(sites[S3], minio, kept[S3], checks)}
    finally:
        for site in sites.values():
            site.stop()
    return {
        "latency_ms": latency,
        "range_seeks_ms": seeks,
        "peak_rss": rss,
        "grant_enforcement": grants,
        "outage": outage,
        "html_proof": html,
        "policy_3a": policy,
    }


def leaked(text: str, minio: minio_local.LocalMinio) -> bool:
    return any(
        word in text for word in (LOOPBACK, minio.credentials.access_key_id, minio.credentials.secret_access_key)
    )


def parse_options(arguments: Sequence[str] | None = None) -> argparse.Namespace:
    scratch = pathlib.Path(tempfile.gettempdir())
    parser = argparse.ArgumentParser()
    parser.add_argument("--json-out", type=pathlib.Path, default=scratch / JSON_NAME)
    parser.add_argument("--report-out", type=pathlib.Path, default=scratch / REPORT_NAME)
    return parser.parse_args(arguments)


def main() -> int:
    options = parse_options()
    checks = Checks()
    image = minio_local.pinned_image()
    root = pathlib.Path(tempfile.mkdtemp(prefix="qd-media-bench-"))
    try:
        minio = minio_local.LocalMinio.launch()
        try:
            measured = run(minio, root, checks)
        finally:
            minio.remove()
    finally:
        shutil.rmtree(root, ignore_errors=True)
    checks.expect("the MinIO container is removed after the run", not minio.listed())
    cost = r2_cost()
    report: Report = {
        "generated_at": datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "environment": {
            "python": platform.python_version(),
            "platform": f"{platform.system()} {platform.machine()}",
            "minio_image": image,
            "object_store_endpoint": "loopback interface, ephemeral port, runtime-generated test keys",
        },
        **measured,
        "r2_cost": cost,
        "recommendation": recommendation(cost),
        "checks": checks.results,
    }
    encoded = json.dumps(report, indent=2, sort_keys=True) + "\n"
    markdown = render(report)
    if leaked(encoded, minio) or leaked(markdown, minio):
        raise RuntimeError("benchmark output contains an address or a test key")
    for path, text in ((options.json_out, encoded), (options.report_out, markdown)):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        sys.stdout.write(f"wrote {path}\n")
    failures = checks.failures()
    sys.stdout.write(f"media benchmark: {len(checks.results) - len(failures)} of {len(checks.results)} checks passed\n")
    for failure in failures:
        sys.stdout.write(f"FAIL: {failure}\n")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
