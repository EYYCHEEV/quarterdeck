import argparse
import http.server
import ipaddress
import socket
import struct

from common import Refused

MAX_BODY = 65536
HEADER = struct.Struct("!4sI44s")


def frame(raw, signature):
    if not isinstance(raw, bytes) or len(raw) > MAX_BODY or not isinstance(signature, str) or len(signature) != 44:
        raise Refused("4xx")
    try:
        signed = signature.encode("ascii")
    except UnicodeError:
        raise Refused("4xx") from None
    return HEADER.pack(b"QDW1", len(raw), signed) + raw


def forward(raw, signature, path="/run/qd-wake-verify/verify.sock"):
    payload = frame(raw, signature)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(10)
        connection.connect(path)
        connection.sendall(payload)
        response = bytearray()
        while len(response) < 4:
            piece = connection.recv(4 - len(response))
            if not piece:
                break
            response.extend(piece)
        if bytes(response) not in {b"204\n", b"400\n", b"401\n", b"403\n", b"413\n", b"503\n"}:
            return 503
        return int(response[:3])


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def log_message(self, *args):
        return

    def log_error(self, *args):
        return

    def do_POST(self):
        self.connection.settimeout(10)
        lengths = self.headers.get_all("Content-Length", [])
        signatures = self.headers.get_all("X-Signature", [])
        if self.path != "/wake" or len(lengths) != 1 or self.headers.get("Transfer-Encoding") is not None:
            self.send_error(400, "")
            return
        if len(signatures) != 1 or len(signatures[0]) != 44:
            self.send_error(401, "")
            return
        try:
            if not lengths[0].isascii() or not lengths[0].isdigit():
                raise ValueError
            length = int(lengths[0])
            if not 0 <= length <= MAX_BODY:
                self.send_error(413, "")
                return
            raw = self.rfile.read(length)
            if len(raw) != length:
                self.send_error(400, "")
                return
            status = self.server.forward(raw, signatures[0])
            self.send_response(status)
            self.send_header("Content-Length", "0")
            self.end_headers()
        except ValueError:
            self.send_error(400, "")
        except (OSError, Refused):
            self.send_error(503, "")

    def send_error(self, code, message=None, explain=None):
        self.send_response(code)
        self.send_header("Content-Length", "0")
        self.end_headers()


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = True
    forward = staticmethod(forward)

    def __init__(self, location, handler):
        address = ipaddress.ip_address(location[0])
        if address.is_unspecified or address.is_multicast:
            raise Refused("4xx")
        self.address_family = socket.AF_INET6 if address.version == 6 else socket.AF_INET
        super().__init__(location, handler)

    def handle_error(self, request, client_address):
        return


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--listen", required=True)
    parser.add_argument("--port", required=True, type=int)
    args = parser.parse_args()
    try:
        with Server((args.listen, args.port), Handler) as server:
            server.serve_forever()
    except Exception:
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
