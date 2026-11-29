import base64
import ipaddress
import json
import os
import sqlite3
import stat
import re
import subprocess
import time
import uuid
from pathlib import Path

from common import Refused, json_object
from deployment import render
from durable import sync_folder
from verify.service import Verifier
from runner.errors import UnresolvedManagement
from runner import identity as helper_identity
from runner.helper_request import HELPER_TIMEOUT, HOST_TIMEOUT, MAXIMUM, QUIET_MARGIN, SETTLE_TIME

PROPERTIES = ("id", "enable", "events", "eventsPolicy", "url", "discardAfter", "throttle", "timeout", "level", "lossy", "allowInvalidCerts", "httpAuth", "httpHeaders", "signatureKey")
RUNTIME = ("common.py", "outbox.py", "durable.py", "notice.py", "verify/service.py", "intake/service.py", "sender/service.py", "broker/service.py", "broker/ledger.py", "broker/dns.py")


class Management:
    def __init__(self, command=None, clock=None, sleep=None):
        self.command = subprocess.run if command is None else command
        self.clock = time.monotonic if clock is None else clock
        self.sleep = time.sleep if sleep is None else sleep
        self.program = Path(__file__).with_name("helper_request.py").read_bytes()
        self.recovering = False
        self.blocked = None

    def wait_until(self, deadline):
        while (remaining := deadline - self.clock()) > 0:
            self.sleep(remaining)

    def reconcile(self, deadline):
        try:
            self.wait_until(deadline + QUIET_MARGIN)
        except Exception:
            self.blocked = "unverified"
            raise UnresolvedManagement(self.blocked) from None
        if self.recovering:
            raise Refused("4xx")
        self.recovering = True
        try:
            first = self.objects()
            self.wait_until(self.clock() + SETTLE_TIME)
            second = self.objects()
            if first != second:
                self.blocked = "unstable"
        except Exception:
            self.blocked = "unverified"
        finally:
            self.recovering = False
        if self.blocked is not None:
            raise UnresolvedManagement(self.blocked) from None
        raise Refused("4xx")

    def request(self, method, path, body=None):
        try:
            if self.blocked is not None:
                raise UnresolvedManagement(self.blocked)
            if (method, path) not in {("POST", "/jmap/"), ("GET", "/healthz/ready")} or (method == "GET" and body is not None) or (method == "POST" and not isinstance(body, dict)):
                raise Refused("4xx")
            calls = body.get("methodCalls", []) if isinstance(body, dict) else []
            mutating = isinstance(calls, (list, tuple)) and any(isinstance(call, (list, tuple)) and call and call[0] == "x:WebHook/set" for call in calls)
            deadline = self.clock() + HELPER_TIMEOUT
            request = json.dumps({"method": method, "path": path, "body": body, "deadline": deadline}, separators=(",", ":"), allow_nan=False).encode()
            if len(request) > MAXIMUM:
                raise Refused("4xx")
            raw = b"".join((
                b"exec 3<<'QD_WAKE_MANAGEMENT_REQUEST'\n",
                base64.b64encode(request),
                b"\nQD_WAKE_MANAGEMENT_REQUEST\nexec /usr/local/bin/python3 -B -I - <<'QD_WAKE_MANAGEMENT_PROGRAM'\n",
                self.program,
                b"\nQD_WAKE_MANAGEMENT_PROGRAM\n",
            ))
            try:
                result = self.command(["/usr/bin/docker", "exec", "-i", "--user", "2200:2200", "quarterdeck-helper-1", "/bin/sh", "-s"], input=raw, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=HOST_TIMEOUT, check=False, env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C"})
            except subprocess.TimeoutExpired:
                if self.recovering:
                    raise Refused("4xx") from None
                self.reconcile(deadline)
            if result.returncode:
                pre_dispatch = result.stdout in {b'{"class":"4xx","stage":"pre-dispatch"}', b'{"class":"4xx","stage":"pre-dispatch"}\n'}
                exact_refusal = result.stdout in {b'{"class":"4xx"}', b'{"class":"4xx"}\n'}
                ordinary = result.returncode == 1 and (pre_dispatch or (not mutating and exact_refusal))
                if not ordinary and not self.recovering:
                    self.reconcile(deadline)
                raise Refused("4xx")
            if len(result.stdout) > 4 * ((MAXIMUM + 2) // 3) + 128:
                raise Refused("4xx")
            envelope = json_object(result.stdout)
            if not isinstance(envelope, dict) or set(envelope) != {"body"}:
                raise Refused("4xx")
            response = base64.b64decode(envelope["body"], validate=True)
            if len(response) > MAXIMUM:
                raise Refused("4xx")
            return json_object(response) if method == "POST" else True
        except UnresolvedManagement:
            raise
        except Exception:
            raise Refused("4xx") from None

    def call(self, method, arguments):
        value = self.request("POST", "/jmap/", {"using": ["urn:ietf:params:jmap:core", "urn:stalwart:jmap"], "methodCalls": [[method, arguments, "wake"]]})
        responses = value.get("methodResponses", [])
        if len(responses) != 1 or responses[0][0] != method or responses[0][2] != "wake":
            raise Refused("4xx")
        return responses[0][1]

    def objects(self):
        result = self.call("x:WebHook/get", {"properties": list(PROPERTIES)})
        objects = {}
        for value in result.get("list", []):
            identity = value["id"]
            clean = {name: value[name] for name in value if name != "signatureKey"}
            clean["signatureKey"] = "signatureKey" in value
            objects[identity] = clean
        return objects

    def create(self, value):
        reply = self.call("x:WebHook/set", {"create": {"qd-wake": value}})
        created = reply.get("created", {}).get("qd-wake", {})
        if reply.get("notCreated") or not isinstance(created.get("id"), str):
            raise Refused("4xx")
        return created["id"]

    def update(self, identity, value):
        reply = self.call("x:WebHook/set", {"update": {identity: value}})
        if identity not in reply.get("updated", {}) or reply.get("notUpdated"):
            raise Refused("4xx")

    def remove(self, identity):
        reply = self.call("x:WebHook/set", {"destroy": [identity]})
        if identity not in reply.get("destroyed", []):
            raise Refused("4xx")

    def health(self):
        return self.request("GET", "/healthz/ready")


def atomic_file(path, raw, mode=0o600, parent_mode=0o700):
    path = Path(path)
    parent = path.parent
    parent.mkdir(mode=parent_mode, parents=True, exist_ok=True)
    for item in (path, parent, *parent.parents):
        if item.is_symlink():
            raise Refused("4xx")
    temporary = parent / (path.name + ".new-" + uuid.uuid4().hex)
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    try:
        os.fchmod(descriptor, mode)
        with os.fdopen(descriptor, "wb", closefd=False) as output:
            output.write(raw)
            output.flush()
            os.fsync(descriptor)
        os.replace(temporary, path)
        directory = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        os.close(descriptor)


def initial_state(folder, name):
    path = folder / name
    if path.exists() or path.is_symlink():
        raise Refused("4xx")
    if name == "ledger.json":
        atomic_file(path, b'{"version":1,"blocked_until":0,"attempts":[]}')
    elif name == "queue.sqlite":
        temporary = folder / (name + ".new-" + uuid.uuid4().hex)
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        os.close(descriptor)
        connection = sqlite3.connect(temporary)
        try:
            connection.execute("PRAGMA synchronous=FULL")
            Verifier.schema(connection)
            connection.execute("INSERT INTO metadata VALUES ('blocked_until', 0)")
            connection.execute("INSERT INTO metadata VALUES ('startup_wait', 0)")
            connection.commit()
        finally:
            connection.close()
        descriptor = os.open(temporary, os.O_RDONLY | os.O_NOFOLLOW)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        os.replace(temporary, path)
        sync_folder(folder)
    else:
        raise Refused("4xx")
    sync_folder(folder.parent)


class LocalOperations:
    def __init__(self, config, api, root=Path("/"), command=subprocess.run, sleep=None):
        address = ipaddress.ip_address(config["mail_address"])
        authority = f"[{address}]" if address.version == 6 else str(address)
        if config["intake_url"] != f"http://{authority}:{config['port']}/wake":
            raise Refused("4xx")
        self.config = config
        self.api = api
        self.root = Path(root)
        self.ownership = self.root / "var/lib/qd-wake-runner/owned-id"
        self.command = command
        self.sleep = time.sleep if sleep is None else sleep
        self.previous = None
        self.created = None
        self.units = ["qd-wake-intake.service", "qd-wake-verify.service", "qd-wake-verify.socket", "qd-wake-broker.service", "qd-wake-broker.socket"]
        for bot in sorted(config["bots"]):
            from common import bot_name
            bot_name(bot)
            self.units.extend([f"qd-wake-sender@{bot}.service", f"qd-wake-sender@{bot}.socket"])

    def execute(self, arguments, raw=None, timeout=30):
        result = self.command(arguments, input=raw, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, check=False, env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin"})
        if result.returncode:
            raise Refused("4xx")
        return result.stdout

    def probe(self, arguments):
        return self.command(arguments, input=None, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30, check=False, env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin"})

    def verify_identity(self):
        if helper_identity.required(self.config):
            helper_identity.verify(self.config, self.execute)

    def snapshot(self):
        self.verify_identity()
        self.previous = self.api.objects()
        if any(item.get("url") == self.config["intake_url"] for item in self.previous.values()):
            raise Refused("4xx")
        self.created = None
        return self.previous

    def install_disabled(self):
        files = render(self.config)
        marker = self.root / "etc/quarterdeck/wake/firewall.ready"
        tables = self.execute(["nft", "list", "tables"])
        if b"table inet qd_wake" in tables:
            if not marker.is_file() or marker.is_symlink() or marker.read_bytes() != b"ready\n":
                raise Refused("4xx")
            self.execute(["systemctl", "stop", *self.units])
            self.execute(["nft", "delete", "table", "inet", "qd_wake"])
        names = ["g qd-wake-intake -", "g qd-wake-verify -", "g qd-wake-senders -", "u qd-wake-intake -:qd-wake-intake - /nonexistent", f"u qd-wake-broker {self.config['broker_uid']} - /nonexistent", "u qd-wake-verify -:qd-wake-verify - /nonexistent"]
        for bot in sorted(self.config["bots"]):
            names += [f"g qdw-{bot} -", f"u qdw-{bot} -:qdw-{bot} - /nonexistent", f"m qdw-{bot} qd-wake-senders"]
        self.execute(["systemd-sysusers", "--inline", *names])
        identity = self.execute(["getent", "passwd", "qd-wake-broker"]).decode("ascii").strip().split(":")
        if len(identity) != 7 or identity[0] != "qd-wake-broker" or identity[2] != str(self.config["broker_uid"]):
            raise Refused("4xx")
        private = self.root / "etc/quarterdeck/wake"
        private.mkdir(mode=0o700, parents=True, exist_ok=True)
        if private.is_symlink():
            raise Refused("4xx")
        private.chmod(0o700)
        for service, state in (("qd-wake-verify", "queue.sqlite"), ("qd-wake-broker", "ledger.json")):
            folder = self.root / "var/lib" / service
            try:
                folder.mkdir(mode=0o700, parents=True)
            except FileExistsError:
                if folder.is_symlink() or not folder.is_dir():
                    raise Refused("4xx")
            else:
                initial_state(folder, state)
                self.execute(["chown", service + ":" + service, str(folder / state), str(folder)])
        for name, text in files.items():
            if name.endswith(".service") or name.endswith(".socket") or ".service.d/" in name:
                destination = self.root / "etc/systemd/system" / name
            else:
                destination = self.root / "etc/quarterdeck/wake" / name
            atomic_file(destination, text.encode())
        source = Path(__file__).parents[1]
        for name in RUNTIME:
            runtime = self.root / "usr/local/lib/qd-wake"
            runtime.mkdir(mode=0o755, parents=True, exist_ok=True)
            runtime.chmod(0o755)
            destination = runtime / name
            destination.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
            destination.parent.chmod(0o755)
            atomic_file(destination, (source / name).read_bytes(), 0o644, 0o755)
        self.execute(["nft", "-c", "-f", str(self.root / "etc/quarterdeck/wake/qd-wake.nft")])
        self.execute(["nft", "-f", str(self.root / "etc/quarterdeck/wake/qd-wake.nft")])
        atomic_file(self.root / "etc/quarterdeck/wake/firewall.ready", b"ready\n")
        self.execute(["systemctl", "daemon-reload"])
        self.execute(["systemctl", "start", "qd-wake-broker.socket", "qd-wake-broker.service"])
        for bot in sorted(self.config["bots"]):
            self.execute(["systemctl", "start", f"qd-wake-sender@{bot}.socket", f"qd-wake-sender@{bot}.service"])
        self.execute(["systemctl", "start", "qd-wake-verify.socket", "qd-wake-verify.service"])
        self.execute(["systemctl", "start", "qd-wake-intake.service"])
        self.execute(["systemctl", "enable", *self.units, "qd-wake-firewall.service"])

    def apply(self, value):
        self.created = self.api.create(value)
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", self.created):
            raise Refused("4xx")
        self.ownership.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        atomic_file(self.ownership, self.created.encode("ascii"), 0o600)

    def load_owned(self):
        try:
            descriptor = os.open(self.ownership, os.O_RDONLY | os.O_NOFOLLOW)
            try:
                info = os.fstat(descriptor)
                if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600 or info.st_size > 128:
                    raise Refused("4xx")
                value = os.read(descriptor, 129).decode("ascii")
            finally:
                os.close(descriptor)
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value):
                raise Refused("4xx")
            return value
        except (OSError, ValueError, UnicodeError):
            raise Refused("4xx") from None

    def own_objects(self):
        current = self.api.objects()
        candidates = {identity: value for identity, value in current.items() if identity not in self.previous and value.get("url") == self.config["intake_url"]}
        if self.created is not None:
            return {self.created: candidates[self.created]} if self.created in candidates else {}
        if len(candidates) > 1:
            raise Refused("4xx")
        return candidates

    def readback(self):
        objects = self.own_objects()
        if len(objects) != 1 or self.created not in objects:
            raise Refused("4xx")
        return {name: value for name, value in objects[self.created].items() if name != "id"}

    def enable(self):
        self.api.update(self.created, {"enable": True})

    def restart(self):
        command = self.config["restart_command"]
        for arguments in command if command and isinstance(command[0], list) else [command]:
            self.execute(arguments, timeout=150)
        self.verify_identity()

    def health(self):
        start = time.monotonic()
        while True:
            try:
                if self.api.health() is True:
                    return True
            except UnresolvedManagement:
                raise
            except Refused:
                pass
            if time.monotonic() - start >= 120:
                return False
            self.sleep(3)

    def network(self):
        listeners = self.execute(["ss", "-H", "-ltn"]).decode("ascii")
        expected = self.config["mail_address"] + ":" + str(self.config["port"])
        matches = [line.split()[3] for line in listeners.splitlines() if len(line.split()) >= 4 and line.split()[3].rsplit(":", 1)[-1] == str(self.config["port"])]
        if matches != [expected] and matches != ["[" + self.config["mail_address"] + "]:" + str(self.config["port"])]:
            return False
        self.execute(["nft", "list", "table", "inet", "qd_wake"])
        senders = [f"qd-wake-sender@{bot}.{kind}" for bot in sorted(self.config["bots"]) for kind in ("service", "socket")]
        self.execute(["systemctl", "is-active", "qd-wake-intake.service", "qd-wake-verify.service", "qd-wake-broker.service", *senders])
        return True

    def disable_remove(self):
        if self.previous is None:
            return
        for identity in self.own_objects():
            self.api.update(identity, {"enable": False})
            self.api.remove(identity)

    def restore(self, previous):
        if self.api.objects() != previous:
            raise Refused("4xx")

    def stop(self):
        self.execute(["systemctl", "stop", *self.units])
        self.execute(["systemctl", "disable", *self.units, "qd-wake-firewall.service"])

    def verify_rollback(self, previous):
        if not self.verify_rollback_once(previous):
            return False
        self.sleep(SETTLE_TIME)
        return self.verify_rollback_once(previous)

    def verify_rollback_once(self, previous):
        if self.api.objects() != previous:
            return False
        for unit in self.units:
            result = self.command(["systemctl", "is-active", unit], stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30, check=False, env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin"})
            if result.returncode == 0 or result.stdout.strip() not in {b"inactive", b"failed", b"unknown"}:
                return False
        return self.api.health() is True
