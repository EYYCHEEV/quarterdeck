from __future__ import annotations

import base64
import datetime
import hashlib
import hmac
import http.client
import urllib.parse
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import BinaryIO, Final

ALGORITHM: Final = "AWS4-HMAC-SHA256"
UNSIGNED_PAYLOAD: Final = "UNSIGNED-PAYLOAD"
EMPTY_SHA256: Final = hashlib.sha256(b"").hexdigest()
DEFAULT_TTL_S: Final = 60
MAX_TTL_S: Final = 300
AWS_MAX_TTL_S: Final = 604800


class SigV4Error(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class Credentials:
    access_key_id: str
    secret_access_key: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class Endpoint:
    scheme: str
    authority: str
    region: str
    service: str = "s3"
    path_style: bool = True

    def locate(self, bucket: str, key: str) -> tuple[str, str]:
        if self.path_style:
            return self.authority, f"/{bucket}/{key}"
        return f"{bucket}.{self.authority}", f"/{key}"


@dataclass(frozen=True, slots=True)
class PresignedPut:
    url: str
    headers: Mapping[str, str]


@dataclass(frozen=True, slots=True)
class HttpResult:
    status: int
    headers: Mapping[str, str]
    body: bytes


def uri_encode(value: str, *, keep_slash: bool = False) -> str:
    return urllib.parse.quote(value, safe="/-_.~" if keep_slash else "-_.~")


def canonical_query(pairs: Iterable[tuple[str, str]]) -> str:
    encoded = sorted((uri_encode(name), uri_encode(value)) for name, value in pairs)
    return "&".join(f"{name}={value}" for name, value in encoded)


def canonical_headers(headers: Mapping[str, str]) -> tuple[str, str]:
    folded = sorted((name.lower(), " ".join(value.split())) for name, value in headers.items())
    block = "".join(f"{name}:{value}\n" for name, value in folded)
    return block, ";".join(name for name, _ in folded)


def canonical_request(
    method: str,
    path: str,
    query: Iterable[tuple[str, str]],
    headers: Mapping[str, str],
    payload_hash: str,
) -> str:
    block, signed = canonical_headers(headers)
    return "\n".join((method, uri_encode(path, keep_slash=True), canonical_query(query), block, signed, payload_hash))


def signing_key(secret_access_key: str, date_stamp: str, region: str, service: str) -> bytes:
    key = ("AWS4" + secret_access_key).encode()
    for part in (date_stamp, region, service, "aws4_request"):
        key = hmac.new(key, part.encode(), hashlib.sha256).digest()
    return key


def timestamps(now: datetime.datetime) -> tuple[str, str]:
    if now.tzinfo is None:
        raise SigV4Error("signing clock must be timezone-aware")
    utc = now.astimezone(datetime.UTC)
    return utc.strftime("%Y%m%dT%H%M%SZ"), utc.strftime("%Y%m%d")


def credential_scope(date_stamp: str, region: str, service: str) -> str:
    return f"{date_stamp}/{region}/{service}/aws4_request"


def string_to_sign(amz_date: str, scope: str, request_text: str) -> str:
    return "\n".join((ALGORITHM, amz_date, scope, hashlib.sha256(request_text.encode()).hexdigest()))


def sign(
    credentials: Credentials,
    *,
    region: str,
    service: str,
    now: datetime.datetime,
    request_text: str,
) -> str:
    amz_date, date_stamp = timestamps(now)
    key = signing_key(credentials.secret_access_key, date_stamp, region, service)
    text = string_to_sign(amz_date, credential_scope(date_stamp, region, service), request_text)
    return hmac.new(key, text.encode(), hashlib.sha256).hexdigest()


def authorization_header(
    credentials: Credentials,
    *,
    region: str,
    service: str,
    method: str,
    path: str,
    query: Iterable[tuple[str, str]],
    headers: Mapping[str, str],
    payload_hash: str,
    now: datetime.datetime,
) -> str:
    _, date_stamp = timestamps(now)
    _, signed = canonical_headers(headers)
    request_text = canonical_request(method, path, query, headers, payload_hash)
    signature = sign(credentials, region=region, service=service, now=now, request_text=request_text)
    scope = credential_scope(date_stamp, region, service)
    return f"{ALGORITHM} Credential={credentials.access_key_id}/{scope}, SignedHeaders={signed}, Signature={signature}"


def presigned_url(
    credentials: Credentials,
    endpoint: Endpoint,
    method: str,
    bucket: str,
    key: str,
    *,
    now: datetime.datetime,
    ttl_s: int,
    query: Mapping[str, str] | None = None,
    headers: Mapping[str, str] | None = None,
) -> str:
    if not 1 <= ttl_s <= AWS_MAX_TTL_S:
        raise SigV4Error("presigned lifetime is outside the SigV4 range")
    amz_date, date_stamp = timestamps(now)
    host, path = endpoint.locate(bucket, key)
    signed_headers = {**(headers or {}), "host": host}
    _, signed = canonical_headers(signed_headers)
    scope = credential_scope(date_stamp, endpoint.region, endpoint.service)
    params = {
        **(query or {}),
        "X-Amz-Algorithm": ALGORITHM,
        "X-Amz-Credential": f"{credentials.access_key_id}/{scope}",
        "X-Amz-Date": amz_date,
        "X-Amz-Expires": str(ttl_s),
        "X-Amz-SignedHeaders": signed,
    }
    request_text = canonical_request(method, path, params.items(), signed_headers, UNSIGNED_PAYLOAD)
    signature = sign(credentials, region=endpoint.region, service=endpoint.service, now=now, request_text=request_text)
    encoded_path = uri_encode(path, keep_slash=True)
    return f"{endpoint.scheme}://{host}{encoded_path}?{canonical_query(params.items())}&X-Amz-Signature={signature}"


@dataclass(frozen=True, slots=True)
class S3Presigner:
    credentials: Credentials
    endpoint: Endpoint
    bucket: str
    default_ttl_s: int = DEFAULT_TTL_S
    max_ttl_s: int = MAX_TTL_S

    def __post_init__(self) -> None:
        if not 1 <= self.default_ttl_s <= self.max_ttl_s <= MAX_TTL_S:
            raise SigV4Error("presigned lifetime policy must satisfy 1 <= default <= max <= 300 seconds")

    def lifetime(self, ttl_s: int | None) -> int:
        chosen = self.default_ttl_s if ttl_s is None else ttl_s
        if not 1 <= chosen <= self.max_ttl_s:
            raise SigV4Error("presigned lifetime is outside the configured policy")
        return chosen

    def get(
        self,
        key: str,
        *,
        now: datetime.datetime,
        ttl_s: int | None = None,
        response_content_type: str | None = None,
        response_content_disposition: str | None = None,
    ) -> str:
        query = {}
        if response_content_type is not None:
            query["response-content-type"] = response_content_type
        if response_content_disposition is not None:
            query["response-content-disposition"] = response_content_disposition
        return presigned_url(
            self.credentials, self.endpoint, "GET", self.bucket, key, now=now, ttl_s=self.lifetime(ttl_s), query=query
        )

    def head(self, key: str, *, now: datetime.datetime, ttl_s: int | None = None) -> str:
        return presigned_url(
            self.credentials, self.endpoint, "HEAD", self.bucket, key, now=now, ttl_s=self.lifetime(ttl_s)
        )

    def put(
        self,
        key: str,
        *,
        now: datetime.datetime,
        sha256_hex: str,
        size_bytes: int,
        content_type: str,
        ttl_s: int | None = None,
    ) -> PresignedPut:
        headers = {
            "content-length": str(size_bytes),
            "content-type": content_type,
            "x-amz-checksum-sha256": base64.b64encode(bytes.fromhex(sha256_hex)).decode(),
        }
        url = presigned_url(
            self.credentials,
            self.endpoint,
            "PUT",
            self.bucket,
            key,
            now=now,
            ttl_s=self.lifetime(ttl_s),
            headers=headers,
        )
        return PresignedPut(url, headers)


def send(
    method: str,
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    body: bytes | BinaryIO | None = None,
    timeout_s: float = 30.0,
    connect: tuple[str, int] | None = None,
) -> HttpResult:
    parts = urllib.parse.urlsplit(url)
    if parts.hostname is None:
        raise SigV4Error("request URL has no host")
    secure = parts.scheme == "https"
    host, port = connect or (parts.hostname, parts.port or (443 if secure else 80))
    factory = http.client.HTTPSConnection if secure else http.client.HTTPConnection
    connection = factory(host, port, timeout=timeout_s)
    target = parts.path + (f"?{parts.query}" if parts.query else "")
    try:
        connection.request(method, target, body=body, headers={"Host": parts.netloc, **(headers or {})})
        response = connection.getresponse()
        payload = response.read()
        return HttpResult(response.status, {name.lower(): value for name, value in response.getheaders()}, payload)
    finally:
        connection.close()


@dataclass(frozen=True, slots=True)
class S3Client:
    credentials: Credentials
    endpoint: Endpoint
    timeout_s: float = 30.0

    def request(
        self,
        method: str,
        bucket: str,
        key: str = "",
        *,
        query: Mapping[str, str] | None = None,
        headers: Mapping[str, str] | None = None,
        body: bytes = b"",
        now: datetime.datetime | None = None,
    ) -> HttpResult:
        moment = now or datetime.datetime.now(datetime.UTC)
        amz_date, _ = timestamps(moment)
        host, path = self.endpoint.locate(bucket, key)
        payload_hash = hashlib.sha256(body).hexdigest()
        pairs = tuple((query or {}).items())
        signed = {**(headers or {}), "host": host, "x-amz-content-sha256": payload_hash, "x-amz-date": amz_date}
        authorization = authorization_header(
            self.credentials,
            region=self.endpoint.region,
            service=self.endpoint.service,
            method=method,
            path=path,
            query=pairs,
            headers=signed,
            payload_hash=payload_hash,
            now=moment,
        )
        sent = {name: value for name, value in signed.items() if name != "host"}
        sent["Authorization"] = authorization
        target = f"{self.endpoint.scheme}://{host}{uri_encode(path, keep_slash=True)}"
        if pairs:
            target += f"?{canonical_query(pairs)}"
        return send(method, target, headers=sent, body=body, timeout_s=self.timeout_s)

    def create_bucket(self, bucket: str) -> HttpResult:
        return self.request("PUT", bucket)

    def put_object(self, bucket: str, key: str, body: bytes, *, content_type: str) -> HttpResult:
        return self.request("PUT", bucket, key, headers={"content-type": content_type}, body=body)

    def get_object(self, bucket: str, key: str, *, byte_range: str | None = None) -> HttpResult:
        return self.request("GET", bucket, key, headers={} if byte_range is None else {"range": byte_range})

    def head_object(self, bucket: str, key: str) -> HttpResult:
        return self.request("HEAD", bucket, key)

    def delete_object(self, bucket: str, key: str) -> HttpResult:
        return self.request("DELETE", bucket, key)
