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
        files, helper_files = look["files"], look["helper_files"]
        targets, mount, overlay_path = look["mount_targets"], look["mount_path"], look["overlay_path"]
    except (KeyError, TypeError):
        raise Refused("4xx") from None
    valid = (
        config.named(config.PROJECT, project),
        config.named(config.NAME, mail),
        config.named(config.NAME, helper),
        config.files(files),
        config.files(helper_files),
        isinstance(targets, list) and all(config.absolute(target) for target in targets),
        config.absolute(mount),
        config.absolute(overlay_path),
    )
    if not all(valid) or any(collides(mount, target) for target in targets):
        raise Refused("4xx")
    sets = path_list(files), path_list(helper_files)
    if any(len(set(paths)) != len(paths) for paths in sets) or any(overlay_path in paths for paths in sets):
        raise Refused("4xx")
    return project, mail, helper, files, helper_files, mount, overlay_path


def path_list(items):
    return [item["path"] for item in items]


def listed_files(files, helper_files):
    listed = [dict(item) for item in files]
    sums = {item["path"]: item["sha256"] for item in listed}
    for item in helper_files:
        if item["path"] not in sums:
            sums[item["path"]] = item["sha256"]
            listed.append(dict(item))
        elif sums[item["path"]] != item["sha256"]:
            raise Refused("4xx")
    return listed


def recreate(project, paths, service):
    return base(project, paths) + ["up", "-d", "--force-recreate", "--no-deps", service]


def render(look):
    project, mail, helper, files, helper_files, mount, overlay_path = checked(look)
    overlay = json.dumps({"services": {mail: {"volumes": [{"type": "bind", "source": HOST_FOLDER, "target": mount, "read_only": True}]}}}, separators=(",", ":")) + "\n"
    listed = listed_files(files, helper_files) + [{"path": overlay_path, "sha256": hashlib.sha256(overlay.encode()).hexdigest()}]
    return {
        "overlay": overlay,
        "compose_files": listed,
        "restart_command": [recreate(project, path_list(files) + [overlay_path], mail), recreate(project, path_list(helper_files), helper)],
    }


def config_check(project, paths, command):
    try:
        completed = command(base(project, paths) + ["config", "--quiet"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=CHECK_TIMEOUT, check=False, env=ENVIRONMENT)
    except (OSError, subprocess.SubprocessError):
        raise Refused("4xx") from None
    if completed.returncode:
        raise Refused("4xx")


def validate(look, result, command):
    project, _, _, files, helper_files, _, _ = checked(look)
    config_check(project, path_list(files) + [result["compose_files"][-1]["path"]], command)
    config_check(project, path_list(helper_files), command)
