import base64
import os
import sys
import tempfile
from pathlib import Path


def main():
    raw = sys.stdin.buffer.read()
    prefix = b"exec 3<<'QD_WAKE_MANAGEMENT_REQUEST'\n"
    marker = b"\nQD_WAKE_MANAGEMENT_REQUEST\nexec /usr/local/bin/python3 -B -I - <<'QD_WAKE_MANAGEMENT_PROGRAM'\n"
    suffix = b"\nQD_WAKE_MANAGEMENT_PROGRAM\n"
    if not raw.startswith(prefix) or not raw.endswith(suffix):
        return 2
    encoded, program = raw[len(prefix):-len(suffix)].split(marker, 1)
    base64.b64decode(encoded, validate=True)
    namespace = {"__name__": "owned_management_fixture"}
    exec(compile(program, "fixed-helper-request", "exec"), namespace)
    namespace["perform"].__defaults__ = (Path(sys.argv[1]),)
    with tempfile.TemporaryFile() as source:
        source.write(encoded + b"\n")
        source.seek(0)
        if source.fileno() != 3:
            os.dup2(source.fileno(), 3)
        return namespace["main"]()


if __name__ == "__main__":
    raise SystemExit(main())
