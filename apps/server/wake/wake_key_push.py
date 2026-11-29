import json
import os
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from common import bot_name, endpoint

SERVER_PATH = "/usr/local/lib/qd-wake/wake_key.py"
MAX_BODY = 16384


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    category = "usage"
    try:
        if len(argv) != 3 or argv[1] != "--host":
            raise ValueError
        bot = bot_name(argv[0])
        host = argv[2]
        if not re.fullmatch(r"(?:[a-z_][a-z0-9_-]*@)?[A-Za-z0-9][A-Za-z0-9.-]{0,252}", host):
            raise ValueError
        category = "credentials"
        url = os.environ.get("QD_WAKE_URL", "")
        key = os.environ.get("QD_WAKE_KEY", "")
        if not url or not key or url.startswith("op://") or key.startswith("op://"):
            raise ValueError
        category = "refused-url"
        target = endpoint(url)
        category = "invalid-body"
        if not 1 <= len(key) <= 4096 or any(not 33 <= ord(character) <= 126 for character in key):
            raise ValueError
        raw = json.dumps({"url": url, "style": "bearer", "key": key}, separators=(",", ":")).encode("ascii")
        if len(raw) > MAX_BODY:
            raise ValueError
        category = "transport"
        command = ["tailscale", "ssh", host, "sudo", "-n", "python3", "-B", "-I", SERVER_PATH, "set", bot]
        result = subprocess.run(command, input=raw, env={"PATH": os.defpath, "LC_ALL": "C"}, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30, check=False, close_fds=True)
        if result.returncode:
            raise ValueError
        print(f"QD_WAKE_KEY_SET bot={bot} host={target.host}")
        return 0
    except Exception:
        print("class=" + category)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
