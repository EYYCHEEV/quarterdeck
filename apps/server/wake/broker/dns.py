import ipaddress
import secrets
import socket
import struct

from common import Refused


def dns_name(raw, offset):
    labels = []
    seen = set()
    end = None
    while True:
        if offset >= len(raw) or offset in seen or len(seen) > 128:
            raise ValueError
        seen.add(offset)
        size = raw[offset]
        if size & 0xC0 == 0xC0:
            if offset + 1 >= len(raw):
                raise ValueError
            end = end if end is not None else offset + 2
            offset = ((size & 0x3F) << 8) | raw[offset + 1]
            continue
        if size & 0xC0 or size > 63 or offset + size + 1 > len(raw):
            raise ValueError
        offset += 1
        if not size:
            return b".".join(labels).decode("ascii").lower(), end if end is not None else offset
        labels.append(raw[offset:offset + size])
        if sum(len(label) + 1 for label in labels) > 254:
            raise ValueError
        offset += size


def read_exact(connection, count):
    result = bytearray()
    while len(result) < count:
        raw = connection.recv(count - len(result))
        if not raw:
            raise Refused("refused-address")
        result.extend(raw)
    return bytes(result)


class Resolver:
    def __init__(self, resolver, factory=socket.socket):
        self.address = ipaddress.ip_address(resolver)
        self.factory = factory

    def exchange(self, packet, tcp=False):
        family = socket.AF_INET if self.address.version == 4 else socket.AF_INET6
        with self.factory(family, socket.SOCK_STREAM if tcp else socket.SOCK_DGRAM) as connection:
            connection.settimeout(5)
            connection.connect((str(self.address), 53))
            if tcp:
                connection.sendall(struct.pack("!H", len(packet)) + packet)
                size = struct.unpack("!H", read_exact(connection, 2))[0]
                if not 12 <= size <= 16384:
                    raise Refused("refused-address")
                return read_exact(connection, size)
            connection.sendall(packet)
            return connection.recv(16385)

    def query(self, host, record_type):
        identity = secrets.randbelow(65536)
        question = b"".join(bytes([len(label)]) + label.encode("ascii") for label in host.split(".")) + b"\x00" + struct.pack("!HH", record_type, 1)
        packet = struct.pack("!HHHHHH", identity, 0x0100, 1, 0, 0, 0) + question
        raw = self.exchange(packet)
        if len(raw) >= 4 and struct.unpack_from("!H", raw, 2)[0] & 0x0200:
            raw = self.exchange(packet, tcp=True)
        if not 12 <= len(raw) <= 16384:
            raise ValueError
        reply_id, flags, questions, answers, authority, extra = struct.unpack_from("!HHHHHH", raw)
        if reply_id != identity or not flags & 0x8000 or flags & 0x7A00 or questions != 1 or answers + authority + extra > 128:
            raise ValueError
        if flags & 15 == 3:
            return []
        if flags & 15:
            raise ValueError
        name, offset = dns_name(raw, 12)
        if name != host or offset + 4 > len(raw) or struct.unpack_from("!HH", raw, offset) != (record_type, 1):
            raise ValueError
        offset += 4
        addresses = []
        allowed_names = {host}
        records = []
        for index in range(answers + authority + extra):
            owner, offset = dns_name(raw, offset)
            if offset + 10 > len(raw):
                raise ValueError
            kind, record_class, ttl, size = struct.unpack_from("!HHIH", raw, offset)
            offset += 10
            if offset + size > len(raw):
                raise ValueError
            if index < answers and record_class == 1:
                records.append((owner, kind, offset, size))
            offset += size
        if offset != len(raw):
            raise ValueError
        for index in range(len(records) + 1):
            for owner, kind, offset, size in records:
                if kind == 5 and owner in allowed_names:
                    canonical, ending = dns_name(raw, offset)
                    if ending > offset + size:
                        raise ValueError
                    allowed_names.add(canonical)
        for owner, kind, offset, size in records:
            if kind in {1, 28}:
                if size != (4 if kind == 1 else 16):
                    raise ValueError
                if owner not in allowed_names:
                    raise ValueError
                addresses.append(str(ipaddress.ip_address(raw[offset:offset + size])))
        return addresses

    def __call__(self, host):
        try:
            return list(dict.fromkeys(self.query(host, 1) + self.query(host, 28)))
        except (ValueError, UnicodeError, OSError, struct.error):
            raise Refused("refused-address") from None
