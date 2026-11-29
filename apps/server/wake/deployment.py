import ipaddress
import json
from pathlib import Path

from common import Refused

UNITS = ("qd-wake-intake.service", "qd-wake-verify.service", "qd-wake-verify.socket", "qd-wake-sender@.service", "qd-wake-broker.service", "qd-wake-sender@.socket", "qd-wake-broker.socket", "qd-wake-keycheck.service", "qd-wake-firewall.service")


def render_host_input_rule(config):
    try:
        address = ipaddress.ip_address(config["mail_address"])
        source = ipaddress.ip_address(config["stalwart_address"])
        subnet = ipaddress.ip_network(config["mail_subnet"], strict=True)
        port = config["port"]
        if address == source or any(value not in subnet or value.is_unspecified or value.is_multicast or value.is_loopback for value in (address, source)):
            raise ValueError
        if type(port) is not int or not 1024 <= port <= 65535:
            raise ValueError
    except (KeyError, TypeError, ValueError):
        raise Refused("4xx") from None
    selector = "ip" if address.version == 4 else "ip6"
    return f'iifname "qd-svc0" {selector} saddr {source} {selector} daddr {address} tcp dport {port} accept\n'


def render(config):
    address = ipaddress.ip_address(config["mail_address"])
    subnet = ipaddress.ip_network(config["mail_subnet"], strict=True)
    resolver = ipaddress.ip_address(config["resolver"])
    uid = config["broker_uid"]
    port = config["port"]
    if address not in subnet or address.is_unspecified or address.is_multicast or address.is_loopback or not isinstance(uid, int) or isinstance(uid, bool) or uid <= 0 or not isinstance(port, int) or not 1024 <= port <= 65535:
        raise Refused("4xx")
    folder = Path(__file__).parent / "units"
    files = {name: (folder / name).read_text() for name in UNITS}
    files["qd-wake-intake.service.d/network.conf"] = "[Service]\nIPAddressAllow=" + str(subnet) + "\nExecStart=\nExecStart=/usr/bin/python3 -B -m intake.service --listen " + str(address) + " --port " + str(port) + "\n"
    files["qd-wake-broker.service.d/network.conf"] = "[Service]\nIPAddressAllow=" + str(resolver) + "\n"
    selector = "ip" if resolver.version == 4 else "ip6"
    files["qd-wake.nft"] = f"""table inet qd_wake {{
 chain dns_only {{
  {selector} daddr {resolver} return
  reject
 }}
 chain broker {{
  tcp dport 443 return
  meta l4proto {{ tcp, udp }} th dport 53 jump dns_only
  reject
 }}
 chain output {{
  type filter hook output priority filter; policy accept;
  meta skuid {uid} jump broker
 }}
}}
"""
    files["recipients.json"] = json.dumps({"recipients": config.get("recipients", {}), "classes": config.get("classes", {})}, separators=(",", ":"))
    files["broker.json"] = json.dumps({"resolver": str(resolver)}, separators=(",", ":"))
    return files
