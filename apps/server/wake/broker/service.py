import pwd
import select
import socket
import threading

from broker.dns import Resolver
from broker.ledger import Ledger
from common import Refused, bot_name, credential, emit, journal_tick, endpoint, global_address, json_object, peer_uid, socket_listener
from outbox import Outbox


def dial_address(address):
    family = socket.AF_INET if address.version == 4 else socket.AF_INET6
    connection = socket.socket(family, socket.SOCK_STREAM)
    try:
        connection.settimeout(15)
        connection.connect((str(address), 443))
        return connection
    except BaseException:
        connection.close()
        raise


class Broker:
    def __init__(self, hosts, ledger, resolver, dial=dial_address, identities=None, log=print, notify=None):
        self.hosts = {}
        for bot, value in hosts.items():
            bot_name(bot)
            if not isinstance(value, dict) or set(value) != {"host", "budget"} or value["budget"] not in {"grok", "other"} or endpoint("https://" + value["host"]).host != value["host"]:
                raise Refused("refused-host")
            self.hosts[bot] = dict(value)
        if identities is None:
            identities = {pwd.getpwnam("qdw-" + bot).pw_uid: bot for bot in hosts}
        if len(identities) != len(hosts) or set(identities.values()) != set(hosts) or any(not isinstance(uid, int) or isinstance(uid, bool) or uid <= 0 for uid in identities):
            raise Refused("refused-host")
        self.identities = dict(identities)
        self.ledger = ledger
        self.resolver = resolver
        self.dial = dial
        self.log = log
        self.notify = notify

    def connect(self, uid, authority):
        bot = self.identities.get(uid)
        if bot is None:
            raise Refused("refused-host")
        expected = self.hosts[bot]["host"] + ":443"
        if authority != expected:
            emit(bot, "refused-host", failure=True, output=self.log)
            raise Refused("refused-host")
        if not self.ledger.reserve(bot, self.hosts[bot]["budget"]):
            emit(bot, "refused-budget", failure=True, output=self.log)
            if self.notify:
                self.notify(bot, "refused-budget")
            raise Refused("refused-budget")
        answers = self.resolver(self.hosts[bot]["host"])
        if not answers or len(answers) > 128:
            raise Refused("refused-address")
        checked = [global_address(answer) for answer in answers]
        return self.dial(checked[0])

    def handle(self, connection):
        upstream = None
        try:
            connection.settimeout(15)
            uid = peer_uid(connection)
            request = bytearray()
            while not request.endswith(b"\r\n\r\n") and len(request) < 512:
                piece = connection.recv(1)
                if not piece:
                    raise Refused("refused-host")
                request.extend(piece)
            fields = bytes(request).decode("ascii").split(" ")
            if len(fields) != 3 or fields[0] != "CONNECT" or fields[2] != "HTTP/1.1\r\n\r\n":
                raise Refused("refused-host")
            upstream = self.connect(uid, fields[1])
            connection.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            relay(connection, upstream)
        except Refused as error:
            codes = {"refused-host": 403, "refused-budget": 429, "refused-address": 502, "timeout": 504}
            try:
                connection.sendall(f"HTTP/1.1 {codes.get(error.category, 403)} Refused\r\n\r\n".encode("ascii"))
            except OSError:
                pass
        except (OSError, UnicodeError, ValueError):
            try:
                connection.sendall(b"HTTP/1.1 504 Refused\r\n\r\n")
            except OSError:
                pass
        finally:
            if upstream is not None:
                upstream.close()


def relay(client, upstream):
    active = [client, upstream]
    while active:
        ready, write, errors = select.select(active, [], active, 30)
        if errors or not ready:
            return
        for source in ready:
            destination = upstream if source is client else client
            data = source.recv(16384)
            if not data:
                return
            destination.sendall(data)


def main():
    try:
        config = json_object(credential("settings"))
        hosts = json_object(credential("hosts"))
        outbox = Outbox(source="wake-broker")
        ledger = Ledger("/var/lib/qd-wake-broker/ledger.json", notify=outbox.write)
        broker = Broker(hosts, ledger, Resolver(config["resolver"]), notify=outbox.write)
        slots = threading.BoundedSemaphore(16)
        def serve(connection):
            try:
                with connection:
                    broker.handle(connection)
            finally:
                slots.release()
        with socket_listener() as listener:
            listener.settimeout(1)
            while True:
                outbox.tick()
                journal_tick()
                try:
                    connection, address = listener.accept()
                except TimeoutError:
                    continue
                if not slots.acquire(blocking=False):
                    connection.close()
                    continue
                threading.Thread(target=serve, args=(connection,), daemon=True).start()
    except Exception:
        emit("all", "refused-host", failure=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
