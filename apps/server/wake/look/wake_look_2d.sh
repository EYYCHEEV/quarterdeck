if ! command -v python3 >/dev/null 2>&1; then
    printf 'QD_WAKE_LOOK tool.python3 "absent"\n'
    printf 'QD_WAKE_LOOK run.status "python3-required"\n'
    exit 0
fi
exec python3 -B -I - "$@" <<'QD_WAKE_LOOK_PY'
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path

NAMES = ("qd-wake-intake", "qd-wake-verify", "qd-wake-broker", "qd-wake-senders")
TOOLS = ("python3", "systemctl", "nft", "getent", "docker", "sudo")
MAIL = "quarterdeck-stalwart-1"
HELPER = "quarterdeck-helper-1"
PATH_VALUE = "/usr/sbin:/usr/bin:/sbin:/bin"
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._@+-]{0,100}")
PATHNAME = re.compile(r"/[A-Za-z0-9._@+/-]{1,200}")
IMAGE_ID = re.compile(r"sha256:[0-9a-f]{64}")
USER_VALUE = re.compile(r"[0-9]{1,10}:[0-9]{1,10}|[A-Za-z0-9._-]{1,32}(?::[A-Za-z0-9._-]{1,32})?")
INTERFACE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,14}")
ENABLED = re.compile(r"[a-z-]{1,24}")
BOT = re.compile(r"[a-z][a-z0-9-]{0,27}")
ACCOUNT = re.compile(r"[a-z_][a-z0-9_-]{0,31}")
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
MOUNTS = "{{range .Mounts}}{{.Destination}}{{println}}{{end}}"
BRIDGE = '{{json (index .Options "com.docker.network.bridge.name")}}'
SECURITY = "{{json .SecurityOptions}}"
BOOT_ID = "/proc/sys/kernel/random/boot_id"
HOST_TABLE = "table inet qd_host"


def emit(facts, output=sys.stdout):
    for name, value in facts.items():
        output.write("QD_WAKE_LOOK " + name + " " + json.dumps(value, separators=(",", ":"), ensure_ascii=True) + "\n")


def command(arguments):
    try:
        result = subprocess.run(arguments, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=8, check=False, env={"PATH": PATH_VALUE, "LC_ALL": "C", "HOME": "/proc/self/fd", "DOCKER_CONFIG": "/proc/self/fd", "PYTHONDONTWRITEBYTECODE": "1"})
        if len(result.stdout) > 16777216:
            return 125, ""
        return result.returncode, result.stdout.decode("utf-8", "replace")
    except Exception:
        return 125, ""


def shown(value, pattern):
    if value is None:
        return None
    return value if isinstance(value, str) and pattern.fullmatch(value) else "unsafe-value"


def canonical(line):
    line = re.sub(r"\s*counter packets [0-9]+ bytes [0-9]+", "", line.strip())
    return re.sub(r"\s+", " ", line).replace("priority filter", "priority 100")


def input_chain(text):
    opened = text.split("chain input {", 1)
    if len(opened) != 2:
        return None
    lines = []
    for line in opened[1].splitlines():
        if line.strip() == "}":
            break
        if line.strip():
            lines.append(canonical(line))
    return lines


class Collector:
    def __init__(self, root=Path("/"), run=command, which=None):
        self.root = Path(root)
        self.run = run
        self.which = which or (lambda name: shutil.which(name, path=PATH_VALUE))
        self.tools = {name: self.which(name) for name in TOOLS}

    def path(self, name):
        return self.root / str(name).lstrip("/")

    def query(self, tool, arguments):
        if not self.tools.get(tool):
            return 127, ""
        return self.run([self.tools[tool], *arguments])

    def inspect(self, container, template):
        code, text = self.query("docker", ["inspect", "--format", template, container])
        if code != 0:
            return None
        try:
            return json.loads(text)
        except ValueError:
            return None

    def listed(self, container, template):
        code, text = self.query("docker", ["inspect", "--format", template, container])
        return text.split() if code == 0 else None

    def metadata(self, name):
        result = {"path": str(name), "state": "absent"}
        try:
            info = self.path(name).lstat()
        except FileNotFoundError:
            return result
        except OSError:
            result["state"] = "unverified"
            return result
        result.update(state="present", owner=info.st_uid, group=info.st_gid, mode=format(stat.S_IMODE(info.st_mode), "04o"), kind="symlink" if stat.S_ISLNK(info.st_mode) else "file" if stat.S_ISREG(info.st_mode) else "directory" if stat.S_ISDIR(info.st_mode) else "other")
        return result

    def entry_names(self, name):
        try:
            names = sorted(item.name for item in self.path(name).iterdir())
        except FileNotFoundError:
            return {"names": [], "other": 0}
        except OSError:
            return {"names": "unverified", "other": 0}
        safe = [item for item in names if NAME.fullmatch(item)]
        return {"names": safe, "other": len(names) - len(safe)}

    def presence(self, database, name):
        code, text = self.query("getent", [database, name])
        return "present" if code == 0 else "absent" if code == 2 else "unverified"

    def userns(self):
        code, text = self.query("docker", ["info", "--format", SECURITY])
        try:
            options = json.loads(text) if code == 0 else None
        except ValueError:
            options = None
        if not isinstance(options, list):
            return "unverified"
        return "yes" if any(isinstance(item, str) and item.split(",")[0] == "name=userns" for item in options) else "no"

    def file_hash(self, name):
        try:
            digest = hashlib.sha256()
            with self.path(name).open("rb") as stream:
                for block in iter(lambda: stream.read(65536), b""):
                    digest.update(block)
            return digest.hexdigest()
        except FileNotFoundError:
            return "absent"
        except OSError:
            return "unverified"

    def compose_model(self, container):
        raw = self.inspect(container, FILES)
        files = None
        if isinstance(raw, str):
            files = []
            for item in raw.split(","):
                if item:
                    files.append({"path": shown(item, PATHNAME), "sha256": self.file_hash(item) if PATHNAME.fullmatch(item) else "unverified"})
        return {"project": shown(self.inspect(container, PROJECT), NAME), "service": shown(self.inspect(container, SERVICE), NAME), "working_dir": shown(self.inspect(container, WORKDIR), PATHNAME), "files": files}

    def start_method(self, working):
        units = []
        scripts = []
        try:
            for item in sorted(self.path("/etc/systemd/system").glob("*.service")):
                if re.fullmatch(r"(?:quarterdeck|qd)[A-Za-z0-9@_.-]*\.service", item.name) and not item.name.startswith("qd-wake"):
                    try:
                        if "compose" in item.read_text(encoding="utf-8", errors="replace"):
                            units.append(item.name)
                    except OSError:
                        continue
        except OSError:
            units = "unverified"
        if isinstance(working, str) and PATHNAME.fullmatch(working):
            try:
                for item in sorted(self.path(working).glob("*.sh")):
                    if item.is_file() and item.stat().st_mode & 0o111 and NAME.fullmatch(item.name):
                        scripts.append(item.name)
            except OSError:
                scripts = "unverified"
        return {"units": units, "scripts": scripts}

    def read_line(self, name):
        try:
            return self.path(name).read_text(encoding="ascii").strip()
        except (OSError, ValueError):
            return None

    def listing(self, folder, suffix):
        try:
            return [folder + "/" + item.name for item in sorted(self.path(folder).iterdir()) if item.name.endswith(suffix) and NAME.fullmatch(item.name)]
        except OSError:
            return []

    def firewall(self):
        found = []
        for name in ["/etc/nftables.conf", *self.listing("/etc/nftables.d", ".nft"), *self.listing("/etc/quarterdeck", ".nft"), *self.listing("/etc/quarterdeck", ".conf")]:
            try:
                data = self.path(name).read_bytes()
            except OSError:
                continue
            if HOST_TABLE in data.decode("utf-8", "replace"):
                found.append((name, data))
        if len(found) == 1:
            name, data = found[0]
            file_fact = {"state": "found", "path": name, "sha256": hashlib.sha256(data).hexdigest(), "candidates": 1}
        else:
            name, data = None, None
            file_fact = {"state": "ambiguous" if found else "none", "path": None, "sha256": None, "candidates": len(found)}
        return file_fact, self.boot_step(name), self.live_match(data)

    def boot_step(self, name):
        unverified = {"unit": "nftables.service", "enabled": "unverified", "loads_file": "unverified"}
        code, text = self.query("systemctl", ["show", "nftables.service", "--property=ExecStart", "--property=UnitFileState"])
        if code != 0:
            return unverified
        state = next((line.split("=", 1)[1] for line in text.splitlines() if line.startswith("UnitFileState=")), "")
        start = next((line for line in text.splitlines() if line.startswith("ExecStart=")), "")
        result = dict(unverified, enabled=state if ENABLED.fullmatch(state) else "unverified")
        if name is None:
            return result
        if name in start:
            result["loads_file"] = "direct"
            return result
        result["loads_file"] = "no"
        for loaded in re.findall(r"-f\s+(/[A-Za-z0-9._@+/-]+)", start):
            try:
                text = self.path(loaded).read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if name in text or name.rsplit("/", 1)[0] + "/" in text:
                result["loads_file"] = "include"
        return result

    def live_match(self, data):
        unverified = {"match": "unverified", "file_rules": None, "live_rules": None}
        code, live_text = self.query("nft", ["list", "chain", "inet", "qd_host", "input"])
        if code != 0 or data is None:
            return unverified
        wanted = input_chain(data.decode("utf-8", "replace"))
        live = input_chain(live_text)
        if wanted is None or live is None:
            return unverified
        return {"match": "yes" if wanted == live else "no", "file_rules": len([item for item in wanted if not item.startswith("type ")]), "live_rules": len([item for item in live if not item.startswith("type ")])}

    def bridges(self):
        names = self.listed(MAIL, NETWORKS)
        result = []
        for name in names or []:
            if not NAME.fullmatch(name):
                result.append({"network": "unsafe-value", "bridge": None})
                continue
            code, text = self.query("docker", ["network", "inspect", "--format", BRIDGE, name])
            try:
                option = json.loads(text) if code == 0 else None
            except ValueError:
                option = None
            bridge = shown(option, INTERFACE) if option else None
            if bridge is None:
                code, text = self.query("docker", ["network", "inspect", "--format", IDENTIFIER, name])
                try:
                    identifier = json.loads(text) if code == 0 else None
                except ValueError:
                    identifier = None
                bridge = "docker0" if name == "bridge" else "br-" + identifier[:12] if isinstance(identifier, str) and re.fullmatch("[0-9a-f]{64}", identifier) else None
            result.append({"network": name, "bridge": bridge})
        return result

    def sudo_word(self, account):
        if not account:
            return "unverified"
        code, text = self.query("sudo", ["-n", "-l", "-U", account])
        if code != 0:
            return "unverified"
        passwordless = [line.strip() for line in text.splitlines() if line.strip().startswith("(") and "NOPASSWD:" in line]
        if any(re.fullmatch(r"\([^)]*\)\s*NOPASSWD:\s*ALL", line) for line in passwordless):
            return "unrestricted"
        return "limited" if passwordless else "none"

    def collect(self, mail_image_id=None, ssh_account=None, bots=()):
        facts = {"run.scope": "host-read-only", **{"tool." + name: "present" if path else "absent" for name, path in self.tools.items()}}
        for key, name in (("etc_quarterdeck", "/etc/quarterdeck"), ("etc_quarterdeck_wake", "/etc/quarterdeck/wake"), ("etc_quarterdeck_secrets", "/etc/quarterdeck/secrets"), ("spool", "/var/spool/qd-notify"), ("spool_wake_verify", "/var/spool/qd-notify/wake-verify"), ("spool_wake_broker", "/var/spool/qd-notify/wake-broker"), ("spool_backup", "/var/spool/qd-notify/backup")):
            facts["path." + key] = self.metadata(name)
        facts["entries.etc_quarterdeck"] = self.entry_names("/etc/quarterdeck")
        for name in [*("qdw-" + bot for bot in bots), *NAMES]:
            facts["user." + name] = self.presence("passwd", name)
            facts["group." + name] = self.presence("group", name)
        facts["mail.user"] = shown(self.inspect(MAIL, USER), USER_VALUE)
        facts["docker.userns_remap"] = self.userns()
        mail, helper = self.compose_model(MAIL), self.compose_model(HELPER)
        facts["compose.mail"], facts["compose.helper"] = mail, helper
        known = mail["files"] is not None and helper["files"] is not None
        facts["compose.same_model"] = "unverified" if not known else "yes" if mail["project"] == helper["project"] and mail["files"] == helper["files"] else "no"
        facts["compose.start"] = self.start_method(mail["working_dir"])
        mounts = self.listed(MAIL, MOUNTS)
        facts["mail.mount_targets"] = "unverified" if mounts is None else sorted({item for item in mounts if PATHNAME.fullmatch(item)})
        mail_id = self.inspect(MAIL, IDENTIFIER)
        mode = self.inspect(HELPER, MODE)
        facts["helper"] = {"image_id": shown(self.inspect(HELPER, IMAGE), IMAGE_ID), "project": helper["project"], "service": helper["service"], "user": shown(self.inspect(HELPER, USER), USER_VALUE), "network_mode_names_mail": "unverified" if not isinstance(mode, str) or not isinstance(mail_id, str) else "yes" if mode == "container:" + mail_id else "no"}
        pid = self.inspect(HELPER, PID)
        host_boot = self.read_line(BOOT_ID)
        inside = self.read_line("/proc/" + str(pid) + "/root" + BOOT_ID) if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0 else None
        facts["clock.same_boot_id"] = "unverified" if host_boot is None or inside is None else "yes" if host_boot == inside else "no"
        facts["firewall.qd_host_file"], facts["firewall.qd_host_boot_step"], facts["firewall.qd_host_live_matches_file"] = self.firewall()
        facts["mail.networks"] = self.bridges()
        image = self.inspect(MAIL, IMAGE)
        facts["mail.image_pin"] = "no-pin-given" if mail_image_id is None else "unverified" if image is None else "yes" if image == mail_image_id else "no"
        code, text = self.query("systemctl", ["list-units", "--all", "--plain", "--no-legend", "--no-pager", "qd-wake*"])
        listed = {line.split()[0] for line in text.splitlines() if line.split() and re.fullmatch(r"qd-wake-[A-Za-z0-9@_.-]+", line.split()[0])} if code == 0 else set()
        facts["units.qd_wake"] = {"count": len(listed), "clean": "yes" if code == 0 else "no"}
        facts["sudo.ssh_account"] = self.sudo_word(ssh_account)
        facts["recreate.duration"] = "not-collected-on-host"
        return facts


def parse_arguments(arguments):
    options = {"mail_image_id": None, "ssh_account": None, "bots": []}
    seen = set()
    for position in range(0, len(arguments), 2):
        name = arguments[position]
        if name not in {"--mail-image-id", "--ssh-account", "--bots"} or name in seen or position + 1 == len(arguments):
            return 1, None
        seen.add(name)
        value = arguments[position + 1]
        if name == "--mail-image-id":
            if not IMAGE_ID.fullmatch(value):
                return 1, None
            options["mail_image_id"] = value
        elif name == "--bots":
            bots = value.split(",")
            if len(set(bots)) != len(bots) or not all(BOT.fullmatch(bot) for bot in bots):
                return 1, None
            options["bots"] = bots
        else:
            if not ACCOUNT.fullmatch(value):
                return 1, None
            options["ssh_account"] = value
    return 0, options


def main(arguments):
    code, options = parse_arguments(arguments)
    if code:
        emit({"run.arguments": "invalid"})
        return 1
    if os.geteuid() != 0:
        emit({"run.user": "not-root"})
        return 1
    try:
        facts = Collector().collect(**options)
    except Exception:
        emit({"run.status": "collection-incomplete"})
        return 1
    emit(facts)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
QD_WAKE_LOOK_PY
