import hashlib
import io
import json
import os
from pathlib import Path

CANARY = "NEVER-PRINT-CANARY-VALUE-7731"
MAIL = "quarterdeck-stalwart-1"
HELPER = "quarterdeck-helper-1"
MAIL_ID = "a1" * 32
MAIL_IMAGE = "sha256:" + "b2" * 32
HELPER_IMAGE = "sha256:" + "c3" * 32
NETWORK_ID = "d4" * 32
HELPER_PID = 4242
BOOT_ID = "5f0c1a7e-0000-4000-8000-123456789abc"
ACCOUNT = "deploy"

USER = "{{json .Config.User}}"
IMAGE = "{{json .Image}}"
IDENTIFIER = "{{json .Id}}"
PID = "{{json .State.Pid}}"
MODE = "{{json .HostConfig.NetworkMode}}"
PROJECT = '{{json (index .Config.Labels "com.docker.compose.project")}}'
SERVICE = '{{json (index .Config.Labels "com.docker.compose.service")}}'
FILES = '{{json (index .Config.Labels "com.docker.compose.project.config_files")}}'
WORKDIR = '{{json (index .Config.Labels "com.docker.compose.project.working_dir")}}'
NETWORKS = "{{range $name, $endpoint := .NetworkSettings.Networks}}{{$name}}{{println}}{{end}}"
BRIDGE = '{{json (index .Options "com.docker.network.bridge.name")}}'
SECURITY = "{{json .SecurityOptions}}"
MOUNTS = "{{range .Mounts}}{{.Destination}}{{println}}{{end}}"
ALL_TEMPLATES = {USER, IMAGE, IDENTIFIER, PID, MODE, PROJECT, SERVICE, FILES, WORKDIR, NETWORKS, BRIDGE, SECURITY, MOUNTS}

FIREWALL_TEXT = (
    "table inet qd_host {\n"
    "    chain input {\n"
    "        type filter hook input priority 100; policy drop;\n"
    '        iifname "lo" accept\n'
    "        ct state established,related accept\n"
    "        tcp dport 443 accept\n"
    "    }\n"
    "}\n"
)
LIVE_CHAIN = (
    "table inet qd_host {\n"
    "\tchain input {\n"
    "\t\ttype filter hook input priority filter; policy drop;\n"
    '\t\tiifname "lo" counter packets 12 bytes 900 accept\n'
    "\t\tct state established,related counter packets 7 bytes 40 accept\n"
    "\t\ttcp dport 443 accept\n"
    "\t}\n"
    "}\n"
)
SUDO_UNRESTRICTED = "User deploy may run the following commands on host:\n    (ALL : ALL) NOPASSWD: ALL\n"
SUDO_LIMITED = "User deploy may run the following commands on host:\n    (root) NOPASSWD: /usr/bin/systemctl status *\n"
SUDO_PASSWORD = "User deploy may run the following commands on host:\n    (ALL : ALL) ALL\n"


def program(folder):
    source = (Path(folder) / "look" / "wake_look_2d.sh").read_text()
    body = source.split("<<'QD_WAKE_LOOK_PY'\n", 1)[1].rsplit("\nQD_WAKE_LOOK_PY", 1)[0]
    namespace = {"__name__": "wake_look_2d_fixture", "__file__": str(Path(folder) / "look" / "wake_look_2d.sh")}
    exec(compile(body, "wake_look_2d.sh:python", "exec"), namespace)
    return namespace


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


class Host:
    def __init__(self, root):
        self.root = Path(root)
        self.commands = []
        self.missing = set()
        self.live_chain = LIVE_CHAIN
        self.sudo = SUDO_UNRESTRICTED
        self.units_code = 0
        self.helper_mode = "container:" + MAIL_ID
        self.helper_boot = BOOT_ID
        self.compose_text = "services:\n  mail:\n    environment:\n      SECRET: " + CANARY + "\n"
        self.override_text = "services:\n  helper: {}\n"
        self.build_files()

    def put(self, name, text="", mode=0o644, directory=False):
        path = self.root / name.lstrip("/")
        if directory:
            path.mkdir(parents=True, exist_ok=True)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        path.chmod(mode)
        return path

    def build_files(self):
        self.put("/etc/quarterdeck", directory=True, mode=0o700)
        self.put("/etc/quarterdeck/wake", directory=True, mode=0o700)
        self.put("/etc/quarterdeck/secrets", directory=True, mode=0o700)
        self.put("/etc/quarterdeck/secrets/wake-mail/inbound", CANARY, mode=0o440)
        self.put("/etc/quarterdeck/stray name", CANARY, mode=0o600)
        self.put("/var/spool/qd-notify", directory=True, mode=0o755)
        self.put("/var/spool/qd-notify/wake-verify", directory=True, mode=0o2770)
        self.put("/var/spool/qd-notify/wake-broker", directory=True, mode=0o2770)
        self.put("/srv/quarterdeck/compose.yml", self.compose_text)
        self.put("/srv/quarterdeck/compose.override.yml", self.override_text)
        self.put("/srv/quarterdeck/up.sh", "echo " + CANARY + "\n", mode=0o755)
        self.put("/srv/quarterdeck/notes.txt", CANARY)
        self.put("/etc/systemd/system/quarterdeck.service", "[Service]\nExecStart=/usr/bin/docker compose up -d\nEnvironment=KEY=" + CANARY + "\n")
        self.put("/etc/systemd/system/quarterdeck-other.service", "[Service]\nExecStart=/usr/bin/true\n")
        self.put("/etc/systemd/system/qd-wake-intake.service", "[Service]\nExecStart=/usr/bin/docker compose up\n")
        self.put("/etc/nftables.conf", FIREWALL_TEXT)
        self.put("/proc/sys/kernel/random/boot_id", BOOT_ID + "\n")
        self.put(f"/proc/{HELPER_PID}/root/proc/sys/kernel/random/boot_id", self.helper_boot + "\n")

    def which(self, name):
        return None if name in self.missing else "/fake/bin/" + name

    def inspect_answers(self):
        files = json.dumps(",".join(["/srv/quarterdeck/compose.yml", "/srv/quarterdeck/compose.override.yml"]))
        answers = {}
        for container, project, service, user, image, identifier in (
            (MAIL, "quarterdeck", "stalwart", "2000:2000", MAIL_IMAGE, MAIL_ID),
            (HELPER, "quarterdeck", "helper", "2200:2200", HELPER_IMAGE, "e5" * 32),
        ):
            for template, value in ((USER, user), (IMAGE, image), (IDENTIFIER, identifier), (PROJECT, project), (SERVICE, service), (WORKDIR, "/srv/quarterdeck")):
                answers[(container, template)] = (0, json.dumps(value))
            answers[(container, FILES)] = (0, files)
        answers[(HELPER, PID)] = (0, json.dumps(HELPER_PID))
        answers[(HELPER, MODE)] = (0, json.dumps(self.helper_mode))
        answers[(MAIL, NETWORKS)] = (0, "quarterdeck_default\n")
        answers[(MAIL, MOUNTS)] = (0, "/opt/stalwart\n/etc/stalwart\n")
        return answers

    def run(self, arguments):
        self.commands.append(list(arguments))
        tool, rest = Path(arguments[0]).name, list(arguments[1:])
        if tool == "docker" and rest[:2] == ["inspect", "--format"] and len(rest) == 4:
            return self.inspect_answers().get((rest[3], rest[2]), (1, ""))
        if tool == "docker" and rest[:3] == ["network", "inspect", "--format"] and len(rest) == 5 and rest[4] == "quarterdeck_default":
            return {BRIDGE: (0, json.dumps("")), IDENTIFIER: (0, json.dumps(NETWORK_ID))}.get(rest[3], (1, ""))
        if tool == "docker" and rest == ["info", "--format", SECURITY]:
            return 0, json.dumps(["name=apparmor", "name=seccomp,profile=builtin", "name=userns"])
        if tool == "getent" and len(rest) == 2:
            known = {("passwd", "qdw-bot-a"), ("group", "qdw-bot-a"), ("group", "qd-wake-senders"), ("passwd", "qd-wake-intake"), ("group", "qd-wake-intake")}
            return (0, "placeholder:x:1\n") if tuple(rest) in known else (2, "")
        if tool == "systemctl" and rest == ["list-units", "--all", "--plain", "--no-legend", "--no-pager", "qd-wake*"]:
            return self.units_code, "qd-wake-intake.service loaded active running x\nqd-wake-verify.socket loaded active listening y\n" if not self.units_code else ""
        if tool == "systemctl" and rest == ["show", "nftables.service", "--property=ExecStart", "--property=UnitFileState"]:
            return 0, "ExecStart={ path=/usr/sbin/nft ; argv[]=/usr/sbin/nft -f /etc/nftables.conf ; ignore_errors=no }\nUnitFileState=enabled\n"
        if tool == "nft" and rest == ["list", "chain", "inet", "qd_host", "input"]:
            return 0, self.live_chain
        if tool == "sudo" and rest == ["-n", "-l", "-U", ACCOUNT]:
            return 0, self.sudo
        raise AssertionError("unexpected external command in fixture")

    def collect(self, namespace, **options):
        options = {"mail_image_id": MAIL_IMAGE, "ssh_account": ACCOUNT, **options}
        collector = namespace["Collector"](self.root, run=self.run, which=self.which)
        return collector.collect(**options)


def render(namespace, facts):
    output = io.StringIO()
    namespace["emit"](facts, output=output)
    text = output.getvalue()
    parsed = {}
    for line in text.splitlines():
        prefix, key, value = line.split(" ", 2)
        if prefix != "QD_WAKE_LOOK":
            raise AssertionError("bad fact prefix")
        parsed[key] = json.loads(value)
    if parsed != facts:
        raise AssertionError("fact-line round trip failed")
    return text


def leaves(value):
    if isinstance(value, dict):
        for item in value.values():
            yield from leaves(item)
    elif isinstance(value, list):
        for item in value:
            yield from leaves(item)
    else:
        yield value


def environment_canary():
    return {"QD_LOOK_CANARY": CANARY, "HOME": str(Path("/nonexistent")), "SSH_AUTH_SOCK": CANARY}


def uid():
    return os.getuid()
