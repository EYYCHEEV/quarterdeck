import argparse
import re
from pathlib import Path

import wake_key
from common import Refused, emit, json_object
from runner.errors import UnresolvedManagement
from runner.operations import LocalOperations, Management
from runner.stage import Stop, checked, preflight
from runner.stage import stage as stage_host
from runner.switch import SwitchOn

STATES = re.compile(r"[a-z]{1,20}\Z")


def desired_object(config):
    return {"enable": False, "events": {"message-ingest.ham": True}, "eventsPolicy": "include", "signatureKey": {"@type": "File", "filePath": config["stalwart_inbound_file"]}, "url": config["intake_url"], "discardAfter": 300000, "throttle": 1000, "timeout": 15000, "level": "info", "lossy": False, "allowInvalidCerts": False, "httpAuth": {"@type": "Unauthenticated"}, "httpHeaders": {}}


def refuse(word):
    print("QD_WAKE_FAIL bot=all class=4xx")
    print(f"QD_WAKE_REFUSED {word}")
    return 3


def unit_state(operations, unit):
    result = operations.probe(["systemctl", "is-active", unit])
    state = result.stdout.strip().decode("ascii", "replace")
    return state if STATES.fullmatch(state) else "unknown"


def check(config, operations, root, owner):
    checked(config)
    lines = []
    sound = True
    try:
        operations.verify_identity()
        lines.append("QD_WAKE_CHECK identity=ok")
        trusted = True
    except Refused:
        lines.append("QD_WAKE_CHECK identity=mismatch")
        trusted = sound = False
    try:
        paired = wake_key.Store(root, owner=owner).keycheck()
    except (wake_key.Failure, OSError):
        paired = False
    lines.append("QD_WAKE_CHECK keys=" + ("ok" if paired else "mismatch"))
    sound = sound and paired
    if trusted:
        try:
            ready = operations.api.health() is True
        except Refused:
            ready = False
        lines.append("QD_WAKE_CHECK ready=" + ("yes" if ready else "no"))
        sound = sound and ready
        try:
            objects = operations.api.objects()
            ours = [item for item in objects.values() if item.get("url") == config["intake_url"]]
            enabled = any(item.get("enable") is True for item in ours)
            lines.append(f"QD_WAKE_CHECK webhook ours={'yes' if ours else 'no'} enabled={'yes' if enabled else 'no'} others={len(objects) - len(ours)}")
        except Refused:
            lines.append("QD_WAKE_CHECK webhook ours=unknown enabled=unknown others=unknown")
            sound = False
    for unit in operations.units:
        lines.append(f"QD_WAKE_CHECK unit={unit} state={unit_state(operations, unit)}")
    loaded = b"table inet qd_wake" in operations.probe(["nft", "list", "tables"]).stdout
    lines.append("QD_WAKE_CHECK firewall inet_qd_wake=" + ("loaded" if loaded else "absent"))
    print("\n".join(lines))
    return 0 if sound else 1


def main(argv=None, owner=0, **options):
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--rollback", action="store_true")
    parser.add_argument("--stage", action="store_true")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args(argv)
    if not (args.execute or args.stage or args.check):
        emit("all", "4xx", failure=True)
        return 2
    root = Path(options.get("root", "/"))
    try:
        config = json_object(Path(args.config).read_bytes())
        if args.stage:
            stage_host(config, root, owner)
            print("QD_WAKE_STAGE ok")
            return 0
        if args.check:
            return check(config, LocalOperations(config, Management(), **options), root, owner)
        if not args.rollback:
            preflight(config, root, owner)
        api = Management()
        operations = LocalOperations(config, api, **options)
        runner = SwitchOn(operations, desired_object(config))
        if args.rollback:
            current = api.objects()
            identity = operations.load_owned()
            if identity in current and current[identity].get("url") != config["intake_url"]:
                emit("all", "4xx", failure=True)
                return 3
            previous = {key: value for key, value in current.items() if key != identity}
            operations.created = identity
            operations.previous = previous
            runner.previous = previous
            passed = runner.rollback()
        else:
            passed = runner.run()
        emit("all", "ok" if passed else "4xx", failure=not passed)
        if runner.management_state is not None:
            print(f"QD_WAKE_STATE management={runner.management_state} rollback=not-verified")
        if not passed and runner.rollback_ok is False:
            return 3
        return 0 if passed else 1
    except Stop as stop:
        return refuse(stop.word)
    except UnresolvedManagement as failure:
        emit("all", "4xx", failure=True)
        print(f"QD_WAKE_STATE management={failure.state} rollback=not-verified")
        return 3
    except Exception:
        emit("all", "4xx", failure=True)
        return 3


if __name__ == "__main__":
    raise SystemExit(main(owner=0))
