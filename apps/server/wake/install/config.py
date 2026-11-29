import re

from common import Refused, bot_name

REQUIRED = (
    "mail_address", "mail_subnet", "resolver", "broker_uid", "port", "bots", "intake_url", "restart_command", "stalwart_inbound_file",
    "mail_container", "helper_container", "compose_project", "helper_service", "helper_image_id", "mail_copy_dir", "compose_files",
)
OPTIONAL = ("stalwart_address", "recipients", "classes")
PROJECT = re.compile(r"[a-z0-9][a-z0-9_-]{0,62}\Z")
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,126}\Z")
IMAGE = re.compile(r"sha256:[0-9a-f]{64}\Z")
DIGEST = re.compile(r"[0-9a-f]{64}\Z")
PATH = re.compile(r"/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*\Z")


def absolute(value):
    return isinstance(value, str) and PATH.fullmatch(value) is not None and ".." not in value.split("/")


def argument_list(value):
    return isinstance(value, list) and bool(value) and all(isinstance(item, str) and item for item in value)


def commands(value):
    if isinstance(value, list) and value and all(isinstance(item, list) for item in value):
        return all(argument_list(item) for item in value)
    return argument_list(value)


def named(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def files(value):
    if not isinstance(value, list) or not value:
        return False
    return all(isinstance(item, dict) and set(item) == {"path", "sha256"} and absolute(item["path"]) and named(DIGEST, item["sha256"]) for item in value)


def validate(config):
    if not isinstance(config, dict) or set(REQUIRED) - set(config) or set(config) - set(REQUIRED) - set(OPTIONAL):
        raise Refused("4xx")
    bots = config["bots"]
    if not isinstance(bots, list) or not bots:
        raise Refused("4xx")
    for bot in bots:
        bot_name(bot)
    rules = (
        named(IMAGE, config["helper_image_id"]),
        named(PROJECT, config["compose_project"]),
        named(NAME, config["mail_container"]),
        named(NAME, config["helper_container"]),
        named(NAME, config["helper_service"]),
        absolute(config["mail_copy_dir"]),
        config["stalwart_inbound_file"] == str(config["mail_copy_dir"]) + "/inbound",
        files(config["compose_files"]),
        commands(config["restart_command"]),
    )
    if not all(rules):
        raise Refused("4xx")
