import base64
import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, "/suite")
from common import Refused
from runner.operations import Management

CANARY = b"placeholder-admin-canary-container-only"
COMMAND = ["/usr/bin/docker", "exec", "-i", "--user", "2200:2200", "quarterdeck-helper-1", "/bin/sh", "-s"]
credential = Path("/run/quarterdeck-admin/credential")
runtime = Path("/var/lib/quarterdeck-helper/runtime.json")
observed = []
commands = []


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *arguments):
        return

    def do_POST(self):
        document = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.answer(json.dumps({"methodResponses": [[document["methodCalls"][0][0], {"list": []}, "wake"]]}).encode())

    def do_GET(self):
        self.answer(b"{}")

    def answer(self, body):
        expected = "Basic " + base64.b64encode(b"captain:" + CANARY).decode()
        if self.headers.get("Authorization") != expected or self.path not in {"/jmap/", "/healthz/ready"}:
            raise AssertionError("stand-in auth or route mismatch")
        observed.append((self.command, self.path))
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def execute(arguments, **options):
    if arguments != COMMAND or options["timeout"] != 20 or options["env"] != {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C"}:
        raise AssertionError("production command contract mismatch")
    if CANARY in options["input"] or CANARY.decode() in repr((arguments, options["env"])):
        raise AssertionError("credential crossed process input boundary")
    commands.append(tuple(arguments))
    result = subprocess.run(["/bin/sh", "-s"], input=options["input"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=options["timeout"], check=False, env=options["env"])
    if CANARY in result.stdout or CANARY in result.stderr:
        raise AssertionError("credential in process output")
    return result


if not os.statvfs("/").f_flag & os.ST_RDONLY:
    raise SystemExit("read-only root required")
if credential.exists() or runtime.exists():
    raise SystemExit("fixture targets already occupied")
server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
server.daemon_threads = True
thread = threading.Thread(target=server.serve_forever, daemon=True)
thread.start()
try:
    credential.write_bytes(CANARY)
    credential.chmod(0o600)
    runtime.write_text(json.dumps({"management": {"username": "captain", "address": server.server_address[0], "port": server.server_address[1]}, "paths": {"adminSecret": "/run/quarterdeck-admin/credential"}}))
    runtime.chmod(0o600)
    api = Management(command=execute)
    if api.objects() != {} or api.health() is not True:
        raise AssertionError("normal carrier workflow failed")
    if observed != [("POST", "/jmap/"), ("GET", "/healthz/ready")]:
        raise AssertionError("wrong carrier request sequence")
    for mode in (0o644, 0):
        credential.chmod(mode)
        try:
            api.health()
        except Refused as error:
            if str(error) != "4xx":
                raise AssertionError("nonfixed credential refusal")
        else:
            raise AssertionError("bad credential mode accepted")
    credential.unlink()
    try:
        api.health()
    except Refused as error:
        if str(error) != "4xx":
            raise AssertionError("nonfixed missing-file refusal")
    else:
        raise AssertionError("missing credential accepted")
    if len(observed) != 2 or len(commands) != 5:
        raise AssertionError("credential failures reached listener")
finally:
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)
    credential.unlink(missing_ok=True)
    runtime.unlink(missing_ok=True)
if thread.is_alive() or credential.exists() or runtime.exists():
    raise AssertionError("owned fixture cleanup incomplete")
print("READ_ONLY_ROOT yes")
print("FIXED_STDIN_CARRIER real-shell-and-python-pass")
print("STANDIN_HTTP basic-auth-post-and-readiness-pass")
print("CREDENTIAL_REFUSALS missing-unreadable-wrong-mode-pass")
print("CANARY no-process-argument-environment-input-or-output-leak")
print("OWN_FIXTURES removed-inside-container")
