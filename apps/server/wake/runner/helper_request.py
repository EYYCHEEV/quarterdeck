import base64
import http.client
import importlib.util
import ipaddress
import json
import math
import os
import signal
import sys
import time
from pathlib import Path

SOCKET_TIMEOUT = 12
HELPER_TIMEOUT = 15
HOST_TIMEOUT = 20
SETTLE_TIME = 3
QUIET_MARGIN = 1
MAXIMUM = 1048576
ADMIN_FILE = "/run/quarterdeck-admin/credential"
_request_attempted = False


def helper_module(root):
    path = root / "opt/quarterdeck/helper/management_transport.py"
    spec = importlib.util.spec_from_file_location("qd_wake_existing_secret_reader", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def checked_json(raw, forbidden):
    def unique(pairs):
        value = {}
        for name, item in pairs:
            if name in value:
                raise ValueError
            value[name] = item
        return value

    def invalid_constant(value):
        raise ValueError

    value = json.loads(raw, object_pairs_hook=unique, parse_constant=invalid_constant)
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, str):
            if any(part in item for part in forbidden):
                raise ValueError
        elif isinstance(item, dict):
            pending.extend(item)
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
    return json.dumps(value, separators=(",", ":"), allow_nan=False).encode()


def remaining(request):
    deadline = request.get("deadline")
    if type(deadline) not in (int, float) or not math.isfinite(deadline):
        raise ValueError
    seconds = min(HELPER_TIMEOUT, deadline - time.monotonic())
    if seconds <= 0:
        raise TimeoutError
    return seconds


def perform(request, root=Path("/")):
    global _request_attempted
    if not isinstance(request, dict) or set(request) != {"method", "path", "body", "deadline"}:
        raise ValueError
    remaining(request)
    method, path, body = request["method"], request["path"], request["body"]
    if (method, path) == ("GET", "/healthz/ready"):
        if body is not None:
            raise ValueError
        payload = None
    elif (method, path) == ("POST", "/jmap/"):
        if not isinstance(body, dict):
            raise ValueError
        payload = json.dumps(body, separators=(",", ":"), allow_nan=False).encode()
        if len(payload) > MAXIMUM:
            raise ValueError
    else:
        raise ValueError
    with (root / "var/lib/quarterdeck-helper/runtime.json").open("rb") as source:
        raw = source.read(65537)
    if len(raw) > 65536:
        raise ValueError
    runtime = json.loads(raw)
    management = runtime["management"]
    address = ipaddress.ip_address(management["address"])
    port = management["port"]
    username = management["username"].encode("ascii")
    if not address.is_loopback or type(port) is not int or not 1024 <= port <= 65535:
        raise ValueError
    if not username or b":" in username or any(not 0x21 <= byte <= 0x7E for byte in username):
        raise ValueError
    if runtime["paths"]["adminSecret"] != ADMIN_FILE:
        raise ValueError
    source = helper_module(root)
    secret = None
    combined = None
    connection = None
    try:
        secret = source.PrivateSecretFile(str(root / ADMIN_FILE.lstrip("/"))).read()
        combined = bytearray(username)
        combined.extend(b":")
        combined.extend(secret)
        authorization = b"Basic " + base64.b64encode(combined)
        _request_attempted = True
        connection = http.client.HTTPConnection(str(address), port, timeout=SOCKET_TIMEOUT)
        remaining(request)
        connection.request(method, path, body=payload, headers={"Authorization": authorization, "Content-Type": "application/json"})
        response = connection.getresponse()
        raw = response.read(MAXIMUM + 1)
        if response.status != 200 or len(raw) > MAXIMUM:
            raise ValueError
        if raw.find(secret) >= 0 or authorization in raw or authorization[6:] in raw:
            raise ValueError
        if method == "POST":
            return checked_json(raw, (secret.decode("ascii"), authorization.decode("ascii"), authorization[6:].decode("ascii")))
        return b""
    finally:
        if connection is not None:
            connection.close()
        source.clear(combined)
        source.clear(secret)


def timed_out(number, frame):
    raise TimeoutError


def main(output=sys.stdout):
    global _request_attempted
    _request_attempted = False
    previous = signal.signal(signal.SIGALRM, timed_out)
    signal.setitimer(signal.ITIMER_REAL, HELPER_TIMEOUT)
    try:
        with os.fdopen(os.dup(3), "rb") as source:
            encoded = source.read(4 * ((MAXIMUM + 2) // 3) + 2)
        raw = base64.b64decode(encoded.removesuffix(b"\n"), validate=True)
        if len(raw) > MAXIMUM:
            raise ValueError
        request = json.loads(raw)
        signal.setitimer(signal.ITIMER_REAL, remaining(request))
        body = perform(request)
        output.write(json.dumps({"body": base64.b64encode(body).decode("ascii")}, separators=(",", ":")) + "\n")
        return 0
    except Exception:
        output.write('{"class":"4xx"}\n' if _request_attempted else '{"class":"4xx","stage":"pre-dispatch"}\n')
        return 1
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


if __name__ == "__main__":
    raise SystemExit(main())
