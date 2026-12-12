import json
import re
import urllib.parse
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass

from qd_cli.contracts import canonical_json
from qd_cli.httpwire import LINK_ERRORS, HttpBody, HttpCall, check_origin
from qd_cli.sockline import reject_constant
from qd_cli.wire import WireConfigError

MEDIA_ROUTE = "/bot/media"
PLAN_ROUTE = "/bot/media/plan"
MODE_DIRECT = "direct"
MODE_PRESIGNED = "presigned"
JSON_HEADERS = {"Content-Type": "application/json"}
HEADER_NAME = re.compile(r"[A-Za-z0-9!#$%&'*+.^_`|~-]+")
HEADER_VALUE = re.compile(r"[\x20-\x7e]*")

Post = Callable[[str, Mapping[str, str], HttpBody], bytes]


class MediaUploadError(Exception):
    pass


@dataclass(frozen=True)
class MediaFacts:
    sha256: str
    size: int
    mime: str


@dataclass(frozen=True)
class PresignedPut:
    url: str
    headers: dict[str, str]


def is_header(name: object, value: object) -> bool:
    return (
        isinstance(name, str)
        and isinstance(value, str)
        and HEADER_NAME.fullmatch(name) is not None
        and HEADER_VALUE.fullmatch(value) is not None
    )


def presigned_put(answer: bytes, size: int) -> PresignedPut | None:
    try:
        plan = json.loads(answer, parse_constant=reject_constant)
    except (ValueError, RecursionError) as error:
        raise MediaUploadError("the upload plan is not JSON") from error
    mode = plan.get("mode") if isinstance(plan, dict) else None
    if mode == MODE_DIRECT:
        return None
    url, headers = (plan.get("url"), plan.get("headers")) if mode == MODE_PRESIGNED else (None, None)
    if not isinstance(url, str) or not isinstance(headers, dict) or not all(map(is_header, headers, headers.values())):
        raise MediaUploadError("the upload plan is malformed")
    try:
        check_origin(url)
    except WireConfigError as error:
        raise MediaUploadError("the upload plan names an address that is neither HTTPS nor this machine") from error
    lengths = [value for name, value in headers.items() if name.lower() == "content-length"]
    if lengths not in ([], [str(size)]):
        raise MediaUploadError("the upload plan is for another size")
    return PresignedPut(url, headers if lengths else {**headers, "Content-Length": str(size)})


def upload_media(
    post: Post,
    call: HttpCall,
    media: MediaFacts,
    chunks: Iterable[bytes],
    fields: Mapping[str, str],
) -> bytes:
    wanted = {"mime": media.mime, "sha256": media.sha256, "size": media.size, **fields}
    target = presigned_put(post(PLAN_ROUTE, JSON_HEADERS, canonical_json(wanted).encode("utf-8")), media.size)
    if target is None:
        query = f"?{urllib.parse.urlencode(fields)}" if fields else ""
        headers = {"Content-Length": str(media.size), "Content-Type": "application/octet-stream"}
        return post(MEDIA_ROUTE + query, headers, chunks)
    try:
        status, _ = call("PUT", target.url, target.headers, chunks)
    except LINK_ERRORS as error:
        raise MediaUploadError(f"the upload address is not reachable ({type(error).__name__})") from error
    if not 200 <= status < 300:
        raise MediaUploadError(f"the upload address answered HTTP {status}")
    return post(f"{MEDIA_ROUTE}/{media.sha256}/complete", JSON_HEADERS, canonical_json(dict(fields)).encode("utf-8"))
