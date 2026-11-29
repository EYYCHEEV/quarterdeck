import json

from common import Refused

IMAGE = "{{json .Image}}"
IDENTIFIER = "{{json .Id}}"
USER = "{{json .Config.User}}"
MODE = "{{json .HostConfig.NetworkMode}}"
PROJECT = '{{json (index .Config.Labels "com.docker.compose.project")}}'
SERVICE = '{{json (index .Config.Labels "com.docker.compose.service")}}'
HELPER_USER = "2200:2200"
FIELDS = ("helper_container", "mail_container", "compose_project", "helper_service", "helper_image_id")


def required(config):
    return all(field in config for field in FIELDS)


def inspect(execute, template, container):
    raw = execute(["docker", "inspect", "--format", template, container])
    try:
        value = json.loads(raw.decode("ascii"))
    except (ValueError, UnicodeError):
        raise Refused("4xx") from None
    if not isinstance(value, str):
        raise Refused("4xx")
    return value


def verify(config, execute):
    helper = config["helper_container"]
    mail = inspect(execute, IDENTIFIER, config["mail_container"])
    facts = (
        (inspect(execute, IMAGE, helper), config["helper_image_id"]),
        (inspect(execute, PROJECT, helper), config["compose_project"]),
        (inspect(execute, SERVICE, helper), config["helper_service"]),
        (inspect(execute, USER, helper), HELPER_USER),
        (inspect(execute, MODE, helper), "container:" + mail),
    )
    if any(found != wanted for found, wanted in facts):
        raise Refused("4xx")
