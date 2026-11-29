import hashlib
import json
import subprocess

import test_runner_acceptance as fixtures

HELPER_IMAGE = "sha256:" + "c3" * 32
MAIL_ID = "a1" * 32
NEW_MAIL_ID = "f6" * 32
MAIL = "mail-1"
HELPER = "helper-1"
IMAGE = "{{json .Image}}"
IDENTIFIER = "{{json .Id}}"
USER = "{{json .Config.User}}"
MODE = "{{json .HostConfig.NetworkMode}}"
PROJECT = '{{json (index .Config.Labels "com.docker.compose.project")}}'
SERVICE = '{{json (index .Config.Labels "com.docker.compose.service")}}'
IDENTITY_TEMPLATES = {IMAGE, IDENTIFIER, USER, MODE, PROJECT, SERVICE}
COMPOSE_TEXT = "services:\n  stalwart: {}\n"


def config(testcase, **updates):
    value = dict(
        fixtures.RunnerAcceptance.config(testcase),
        mail_container=MAIL,
        helper_container=HELPER,
        compose_project="quarterdeck",
        helper_service="helper",
        helper_image_id=HELPER_IMAGE,
        mail_copy_dir="/run/qd-wake-mail",
        stalwart_inbound_file="/run/qd-wake-mail/inbound",
        compose_files=[{"path": "/srv/quarterdeck/compose.yml", "sha256": hashlib.sha256(COMPOSE_TEXT.encode()).hexdigest()}],
    )
    value.update(updates)
    return value


class Host(fixtures.Host):
    def __init__(self, events=None, **options):
        super().__init__(**options)
        self.events = [] if events is None else events
        self.all_calls = []
        self.all_options = []
        self.enabled = set()
        self.docker = {
            (HELPER, IMAGE): HELPER_IMAGE,
            (HELPER, PROJECT): "quarterdeck",
            (HELPER, SERVICE): "helper",
            (HELPER, USER): "2200:2200",
            (HELPER, MODE): "container:" + MAIL_ID,
            (MAIL, IDENTIFIER): MAIL_ID,
        }
        self.after_restart = {}
        self.restart = ["standin-mail-server", "restart"]

    def __call__(self, args, **kwargs):
        self.all_calls.append(tuple(args))
        self.all_options.append(kwargs)
        if args[0] == "docker" and args[1:3] == ["inspect", "--format"]:
            self.events.append(("docker", args[3]))
            return subprocess.CompletedProcess(args, 0, json.dumps(self.docker[(args[4], args[3])]).encode(), b"")
        if list(args) == self.restart:
            self.events.append("restart")
            self.docker.update(self.after_restart)
        result = super().__call__(args, **kwargs)
        if result.returncode == 0 and args[:2] == ["systemctl", "enable"]:
            self.enabled.update(args[2:])
        if result.returncode == 0 and args[:2] == ["systemctl", "disable"]:
            self.enabled.difference_update(args[2:])
        return result


class Api(fixtures.Api):
    def __init__(self, events=None):
        super().__init__()
        self.events = [] if events is None else events

    def objects(self):
        self.events.append("objects")
        return super().objects()

    def health(self):
        self.events.append("health")
        return True
