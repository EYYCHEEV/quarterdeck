import hashlib
import json
import subprocess

from common import Refused
from install import config

HOST_FOLDER = "/etc/quarterdeck/secrets/wake-mail"
CHECK_TIMEOUT = 60
ENVIRONMENT = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin"}


def base(project, paths):
    arguments = ["docker", "compose", "-p", project]
    for path in paths:
        arguments += ["-f", path]
    return arguments


def collides(mount, target):
    return mount == target or mount.startswith(target + "/") or target.startswith(mount + "/")


def checked(look):
    try:
        project, mail, helper = look["project"], look["mail_service"], look["helper_service"]
        files, targets, mount, overlay_path = look["files"], look["mount_targets"], look["mount_path"], look["overlay_path"]
    except (KeyError, TypeError):
        raise Refused("4xx") from None
    valid = (
        config.named(config.PROJECT, project),
        config.named(config.NAME, mail),
        config.named(config.NAME, helper),
        config.files(files),
        isinstance(targets, list) and all(config.absolute(target) for target in targets),
        config.absolute(mount),
        config.absolute(overlay_path),
    )
    if not all(valid) or any(collides(mount, target) for target in targets):
        raise Refused("4xx")
    return project, mail, helper, files, mount, overlay_path


def render(look):
    project, mail, helper, files, mount, overlay_path = checked(look)
    overlay = json.dumps({"services": {mail: {"volumes": [{"type": "bind", "source": HOST_FOLDER, "target": mount, "read_only": True}]}}}, separators=(",", ":")) + "\n"
    listed = [dict(item) for item in files] + [{"path": overlay_path, "sha256": hashlib.sha256(overlay.encode()).hexdigest()}]
    arguments = base(project, [item["path"] for item in listed])
    return {
        "overlay": overlay,
        "compose_files": listed,
        "restart_command": [arguments + ["up", "-d", "--force-recreate", "--no-deps", service] for service in (mail, helper)],
    }


def validate(look, result, command):
    arguments = base(checked(look)[0], [item["path"] for item in result["compose_files"]]) + ["config", "--quiet"]
    try:
        completed = command(arguments, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=CHECK_TIMEOUT, check=False, env=ENVIRONMENT)
    except (OSError, subprocess.SubprocessError):
        raise Refused("4xx") from None
    if completed.returncode:
        raise Refused("4xx")
