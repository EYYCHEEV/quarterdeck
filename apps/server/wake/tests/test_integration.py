from support import seed_ledger, seed_queue, verifier_forward
import contextlib
import io
import json
import os
import socket
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from broker.ledger import Ledger
from broker.service import Broker
from common import Wake, emit
from intake.service import Handler
from verify.service import Verifier as Intake, dispatch
from sender.service import BrokerTunnel, Sender
from support import KEY, SafeTest
from test_sender import Context


class HttpWire:
    def __init__(self, raw):
        self.input = io.BytesIO(raw)
        self.output = bytearray()

    def makefile(self, *args, **kwargs):
        return self.input

    def sendall(self, raw):
        self.output.extend(raw)

    def settimeout(self, value):
        return


class IntegrationAcceptance(SafeTest):
    def intake(self):
        return Intake(seed_queue(self.directory / "queue.sqlite"), KEY, {"bot-a@example.invalid": "bot-a"}, clock=self.clock)

    def test_http_signed_batch_and_errors_leak_no_content(self):
        intake = self.intake()
        raw, signature = self.signed([self.event()])
        request = b"POST /wake HTTP/1.0\r\nContent-Length: " + str(len(raw)).encode() + b"\r\nX-Signature: " + signature.encode() + b"\r\n\r\n" + raw
        wire = HttpWire(request)
        output = io.StringIO()
        with contextlib.redirect_stderr(output), contextlib.redirect_stdout(output):
            Handler(wire, ("standin-client", 0), SimpleNamespace(forward=verifier_forward(intake)))
        self.assertIn(b" 204 ", wire.output.split(b"\r\n", 1)[0])
        self.assertEqual(bytes(wire.output).split(b"\r\n\r\n", 1)[1], b"")
        self.assertNotIn("placeholder-private", output.getvalue())
        self.assertEqual(intake.take().bot, "bot-a")
        for head in (b"POST /wake HTTP/1.0\r\nContent-Length: 65537", b"POST /wake HTTP/1.0\r\nContent-Length: 1\r\nContent-Length: 1", b"POST /wake HTTP/1.0\r\nTransfer-Encoding: chunked\r\nContent-Length: 1", b"GET /placeholder-private HTTP/1.0"):
            wire = HttpWire(head + b"\r\n\r\n")
            Handler(wire, ("standin-client", 0), SimpleNamespace(forward=verifier_forward(intake)))
            self.assertNotIn(b"placeholder-private", wire.output)
            self.assertEqual(bytes(wire.output).split(b"\r\n\r\n", 1)[1], b"")

    def test_complete_standin_flow_through_real_unix_sockets(self):
        if os.getuid() == 0:
            self.skipTest("needs a non-root user: the broker refuses uid 0 as a bot identity by design")
        intake = self.intake()
        self.assertEqual(intake.receive(*self.signed([self.event()])), 204)
        wake = intake.take()
        broker_path = self.directory / "broker.sock"
        sender_path = self.directory / "bot-a.sock"
        receiver_request = bytearray()
        errors = []
        logs = io.StringIO()
        peers = []
        def receive(connection):
            try:
                connection.settimeout(3)
                while b"\r\n\r\n" not in receiver_request:
                    receiver_request.extend(connection.recv(1024))
                header, body = bytes(receiver_request).split(b"\r\n\r\n", 1)
                length = int(next(line.split(b":", 1)[1] for line in header.split(b"\r\n") if line.lower().startswith(b"content-length:")))
                while len(body) < length:
                    chunk = connection.recv(1024)
                    if not chunk:
                        raise AssertionError("incomplete standin request")
                    receiver_request.extend(chunk)
                    body += chunk
                connection.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 25\r\n\r\nplaceholder-private-reply")
            except BaseException as error:
                errors.append(type(error).__name__)
            finally:
                connection.close()
        def dial(address):
            local, remote = socket.socketpair()
            peers.append(threading.Thread(target=receive, args=(remote,)))
            peers[-1].start()
            return local
        broker = Broker({"bot-a": {"host": "wake.example.invalid", "budget": "grok"}}, Ledger(seed_ledger(self.directory / "ledger"), clock=self.clock), lambda host: ["8.8.8.8"], dial, identities={os.getuid(): "bot-a"}, log=lambda line: None)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as broker_socket, socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sender_socket:
            broker_socket.bind(str(broker_path))
            sender_socket.bind(str(sender_path))
            broker_socket.listen(1)
            sender_socket.listen(1)
            broker_socket.settimeout(3)
            sender_socket.settimeout(3)
            sender = Sender("bot-a", {"url": "https://wake.example.invalid/routine", "style": "bearer", "key": "placeholder-outbound-test-only"}, tunnel=BrokerTunnel(str(broker_path)), context_factory=Context, clock=self.clock)
            def broker_worker():
                try:
                    connection, address = broker_socket.accept()
                    with connection:
                        broker.handle(connection)
                except BaseException as error:
                    errors.append(type(error).__name__)
            def sender_worker():
                try:
                    connection, address = sender_socket.accept()
                    with connection:
                        sender.handle(connection, os.getuid())
                except BaseException as error:
                    errors.append(type(error).__name__)
            threads = [threading.Thread(target=broker_worker), threading.Thread(target=sender_worker)]
            with contextlib.redirect_stdout(logs), contextlib.redirect_stderr(logs):
                for thread in threads:
                    thread.start()
                category = dispatch(wake, directory=str(self.directory))
                intake.finish(wake, category)
                for thread in threads:
                    thread.join(5)
                for thread in peers:
                    thread.join(5)
            self.assertFalse(any(thread.is_alive() for thread in threads + peers))
        self.assertEqual(errors, [])
        self.assertEqual(category, "ok")
        self.assertEqual(logs.getvalue(), "QD_WAKE_SENT bot=bot-a class=ok\n")
        self.assertNotIn("placeholder", logs.getvalue())
        header, body = bytes(receiver_request).split(b"\r\n\r\n", 1)
        self.assertEqual(json.loads(body), {"event": "quarterdeck.mail", "bot": "bot-a", "at": wake.at})
        self.assertNotIn(b"placeholder-private-subject", receiver_request)
        self.captured_logs = logs.getvalue()

    def test_spoofed_sender_peer_is_rejected_before_any_attempt(self):
        sender = Sender("bot-a", {"url": "https://wake.example.invalid/routine", "style": "bearer", "key": "placeholder-test-only"})
        local, remote = socket.socketpair()
        with local, remote, contextlib.redirect_stdout(io.StringIO()):
            sender.handle(local, os.getuid() + 1)
            self.assertEqual(remote.recv(64), b"4xx\n")

    def test_log_output_is_only_bot_and_fixed_class(self):
        output = []
        emit("bot-a", "ok", output=output.append)
        emit("bot-a", "refused-budget", failure=True, output=output.append)
        self.assertEqual(output, ["QD_WAKE_SENT bot=bot-a class=ok", "QD_WAKE_FAIL bot=bot-a class=refused-budget"])
