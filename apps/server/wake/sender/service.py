import argparse
import base64
import hmac
import http.client
import json
import pwd
import socket
import ssl
import time

from common import ATTEMPT, Refused, bot_name, credential, emit, endpoint, json_object, peer_uid, socket_listener, timestamp, wake_message


class BrokerTunnel:
    def __init__(self, path="/run/qd-wake-broker/broker.sock"):
        self.path = path

    def open(self, host):
        connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            connection.settimeout(15)
            connection.connect(self.path)
            connection.sendall(f"CONNECT {host}:443 HTTP/1.1\r\n\r\n".encode("ascii"))
            received = bytearray()
            while not received.endswith(b"\r\n\r\n") and len(received) < 256:
                piece = connection.recv(1)
                if not piece:
                    raise Refused("timeout")
                received.extend(piece)
            first = bytes(received).split(b"\r\n", 1)[0]
            if first != b"HTTP/1.1 200 Connection Established":
                categories = {b"403": "refused-host", b"429": "refused-budget", b"502": "refused-address", b"504": "timeout"}
                fields = first.split(b" ")
                raise Refused(categories.get(fields[1] if len(fields) > 1 else b"", "4xx"))
            if not received.endswith(b"\r\n\r\n"):
                raise Refused("4xx")
            return connection
        except BaseException:
            connection.close()
            raise


class Sender:
    def __init__(self, bot, secret, tunnel=None, context_factory=ssl.create_default_context, clock=time.time):
        self.bot = bot_name(bot)
        if not isinstance(secret, dict) or set(secret) != {"url", "style", "key"}:
            raise Refused("refused-url")
        endpoint(secret["url"])
        if secret["style"] not in {"bearer", "signed"} or not isinstance(secret["key"], str) or not 1 <= len(secret["key"]) <= 4096:
            raise Refused("refused-url")
        if any(ord(character) < 33 or ord(character) > 126 for character in secret["key"]):
            raise Refused("refused-url")
        self.url = secret["url"]
        self.style = secret["style"]
        self.key = secret["key"]
        if self.style == "signed":
            try:
                decoded = base64.b64decode(self.key.removeprefix("whsec_"), validate=True)
                if len(decoded) < 16:
                    raise ValueError
            except (ValueError, TypeError):
                raise Refused("refused-url") from None
        self.tunnel = tunnel or BrokerTunnel()
        self.context_factory = context_factory
        self.clock = clock

    def attempt(self, wake):
        transport = connection = secured = None
        try:
            if wake.bot != self.bot or not isinstance(wake.id, str) or not ATTEMPT.fullmatch(wake.id):
                raise Refused("4xx")
            timestamp(wake.at)
            target = endpoint(self.url)
            body = json.dumps({"event": "quarterdeck.mail", "bot": self.bot, "at": wake.at}, separators=(",", ":")).encode("ascii")
            headers = {"Content-Type": "application/json", "Content-Length": str(len(body)), "Connection": "close"}
            if self.style == "bearer":
                headers["Authorization"] = "Bearer " + self.key
            else:
                sent_at = str(int(self.clock()))
                signed = wake.id.encode("ascii") + b"." + sent_at.encode("ascii") + b"." + body
                key = base64.b64decode(self.key.removeprefix("whsec_"), validate=True)
                signature = base64.b64encode(hmac.digest(key, signed, "sha256")).decode("ascii")
                headers.update({"webhook-id": wake.id, "webhook-timestamp": sent_at, "webhook-signature": "v1," + signature})
            transport = self.tunnel.open(target.host)
            context = self.context_factory()
            if not context.check_hostname or context.verify_mode != ssl.CERT_REQUIRED:
                raise Refused("tls")
            secured = context.wrap_socket(transport, server_hostname=target.host)
            connection = http.client.HTTPConnection(target.host, 443, timeout=15)
            connection.sock = secured
            connection.request("POST", target.target, body=body, headers=headers)
            response = connection.getresponse()
            status = response.status
            response.read(4096)
            response.close()
            if status == 200 if self.style == "bearer" else 200 <= status < 300:
                return "ok"
            return "5xx" if status >= 500 else "4xx"
        except Refused as error:
            return error.category
        except ssl.SSLError:
            return "tls"
        except (TimeoutError, OSError):
            return "timeout"
        except (ValueError, TypeError, http.client.HTTPException):
            return "4xx"
        finally:
            if connection is not None:
                connection.close()
            elif secured is not None:
                secured.close()
            elif transport is not None:
                transport.close()

    def handle(self, connection, verifier_uid):
        try:
            if peer_uid(connection) != verifier_uid:
                raise Refused("4xx")
            connection.settimeout(15)
            raw = bytearray()
            while not raw.endswith(b"\n") and len(raw) < 256:
                piece = connection.recv(1)
                if not piece:
                    raise Refused("4xx")
                raw.extend(piece)
            if not raw.endswith(b"\n"):
                raise Refused("4xx")
            wake = wake_message(self.bot, bytes(raw))
            category = self.attempt(wake)
        except Refused as error:
            category = error.category
        except (ValueError, TypeError, OSError):
            category = "4xx"
        try:
            connection.sendall(category.encode("ascii") + b"\n")
        except OSError:
            pass
        emit(self.bot, category, failure=category != "ok")


def authorized_uid():
    return pwd.getpwnam("qd-wake-verify").pw_uid


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--bot", required=True)
    args = parser.parse_args()
    try:
        bot = bot_name(args.bot)
        sender = Sender(bot, json_object(credential("outbound")))
        verifier_uid = authorized_uid()
        with socket_listener() as listener:
            while True:
                connection, address = listener.accept()
                with connection:
                    sender.handle(connection, verifier_uid)
    except Exception:
        emit(args.bot if args.bot and len(args.bot) < 29 else "all", "4xx", failure=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
