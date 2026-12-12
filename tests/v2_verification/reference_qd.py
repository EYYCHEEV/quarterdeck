import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from collections.abc import Sequence

URL_ENV = "V2_REFERENCE_URL"
TOKEN_ENV = "V2_REFERENCE_TOKEN"


def listed(raw: str | None) -> list[str] | None:
    return None if raw is None else [part for part in raw.split(",") if part]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="qd", description="Stand-in qd reply for the reference contract server.")
    commands = parser.add_subparsers(dest="command", required=True)
    reply = commands.add_parser("reply")
    reply.add_argument("--seat", required=True)
    reply.add_argument("--client-id", required=True)
    reply.add_argument("--to")
    reply.add_argument("--quote")
    reply.add_argument("--attach")
    reply.add_argument("body", nargs="+")
    args = parser.parse_args(argv)
    raw = sys.stdin.buffer.read() if args.body == ["-"] else " ".join(args.body).encode("utf-8", "surrogateescape")
    op: dict[str, object] = {
        "op": "seat_reply",
        "actor": args.seat,
        "seat": args.seat,
        "client_id": args.client_id,
        "text": raw.decode("utf-8", "surrogatepass"),
    }
    if args.to is not None:
        op["answers"] = listed(args.to)
    if args.quote is not None:
        op["quote"] = {"msg_id": args.quote}
    if args.attach is not None:
        op["attachments"] = listed(args.attach)
    request = urllib.request.Request(
        os.environ[URL_ENV] + "/__verify/op",
        data=json.dumps(op).encode("utf-8"),
        headers={"X-Verify-Token": os.environ[TOKEN_ENV], "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            answer = json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, ValueError) as error:
        sys.stderr.write(f"qd: the reference server did not answer: {type(error).__name__}\n")
        return 2
    body = answer.get("body") if isinstance(answer.get("body"), dict) else {}
    sys.stdout.write(json.dumps({**body, "code": answer.get("code"), "status": answer.get("status")}) + "\n")
    return 0 if 200 <= int(answer.get("status") or 0) < 300 else 1


if __name__ == "__main__":
    sys.exit(main())
