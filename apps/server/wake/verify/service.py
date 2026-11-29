import base64
import hashlib
import hmac
import json
import pwd
import struct
import socket
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from common import ACCOUNT_LIMIT, BOT_LIMIT, CLASSES, HOUR, SPACING, Refused, Wake, bot_name, credential, emit, json_object, timestamp, utc_time, peer_uid, socket_listener, journal_tick
from outbox import Outbox, flush_reports
from durable import recover
from intake.service import HEADER, MAX_BODY

MAX_EVENTS = 100
WINDOW = 900
RETRIES = (120, 360, 960)


class Verifier:
    def __init__(self, path, key, recipients, clock=time.time, classes=None):
        self.path = str(path)
        self.key = key
        self.clock = clock
        self.recipients = {recipient: bot_name(bot) for recipient, bot in recipients.items()}
        self.bots = set(self.recipients.values())
        self.classes = classes or {bot: "grok" for bot in self.bots}
        self.lock = threading.RLock()
        self.path_parent = Path(path).parent
        self.path_parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        missing = not Path(self.path).exists()
        reset = missing
        if not missing:
            try:
                with self.transaction() as connection:
                    check = connection.execute("PRAGMA quick_check").fetchone()
                    tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                    if check != ("ok",) or not {"seen", "queue", "attempts", "failures", "reports", "metadata"} <= tables:
                        raise sqlite3.DatabaseError
                    now = self.clock()
                    connection.execute("UPDATE queue SET inflight=0, due=max(due, ?) WHERE inflight=1", (now + SPACING,))
            except (sqlite3.Error, OSError):
                reset = True
        if reset:
            def prepare(temporary):
                connection = sqlite3.connect(temporary)
                try:
                    connection.execute("PRAGMA journal_mode=OFF")
                    connection.execute("PRAGMA synchronous=OFF")
                    self.schema(connection)
                    now = self.clock()
                    connection.execute("INSERT INTO metadata VALUES ('blocked_until', ?)", (now + HOUR,))
                    connection.execute("INSERT INTO metadata VALUES ('startup_wait', ?)", (now + SPACING,))
                    connection.commit()
                finally:
                    connection.close()
            recover(Path(self.path), prepare)

    @contextmanager
    def transaction(self):
        with self.lock:
            connection = sqlite3.connect(Path(self.path).absolute().as_uri() + "?mode=rw", uri=True, timeout=10, isolation_level=None)
            try:
                connection.execute("PRAGMA synchronous=FULL")
                connection.execute("PRAGMA journal_mode=DELETE")
                connection.execute("BEGIN IMMEDIATE")
                yield connection
                connection.commit()
            except BaseException:
                connection.rollback()
                raise
            finally:
                connection.close()

    @staticmethod
    def schema(connection):
        connection.execute("CREATE TABLE IF NOT EXISTS seen (digest TEXT PRIMARY KEY, expires REAL NOT NULL)")
        connection.execute("CREATE TABLE IF NOT EXISTS queue (bot TEXT PRIMARY KEY, id TEXT NOT NULL, at TEXT NOT NULL, due REAL NOT NULL, retry INTEGER NOT NULL DEFAULT 0, inflight INTEGER NOT NULL DEFAULT 0, dirty INTEGER NOT NULL DEFAULT 0)")
        connection.execute("CREATE TABLE IF NOT EXISTS attempts (bot TEXT NOT NULL, at REAL NOT NULL, budget TEXT NOT NULL)")
        connection.execute("CREATE INDEX IF NOT EXISTS attempts_time ON attempts(at)")
        connection.execute("CREATE TABLE IF NOT EXISTS failures (bot TEXT PRIMARY KEY, streak INTEGER NOT NULL, reported INTEGER NOT NULL)")
        connection.execute("CREATE TABLE IF NOT EXISTS reports (id INTEGER PRIMARY KEY, bot TEXT NOT NULL, class TEXT NOT NULL, recovered INTEGER NOT NULL)")
        connection.execute("CREATE TABLE IF NOT EXISTS metadata (name TEXT PRIMARY KEY, value REAL NOT NULL)")

    def receive(self, raw, signature):
        if not isinstance(raw, bytes) or len(raw) > MAX_BODY:
            return 413
        expected = base64.b64encode(hmac.digest(self.key, raw, "sha256")).decode("ascii")
        if not isinstance(signature, str) or len(signature) != len(expected):
            return 401
        try:
            authenticated = hmac.compare_digest(expected, signature)
        except TypeError:
            authenticated = False
        if not authenticated:
            return 401
        try:
            document = json_object(raw)
            if not isinstance(document, dict) or set(document) != {"events"} or not isinstance(document["events"], list):
                return 400
            if len(document["events"]) > MAX_EVENTS:
                return 413
            now = self.clock()
            selected = []
            for event in document["events"]:
                if not isinstance(event, dict) or set(event) != {"id", "createdAt", "type", "data"}:
                    return 400
                if event["type"] != "message-ingest.ham":
                    continue
                event_id = event["id"]
                if not isinstance(event_id, str) or not 1 <= len(event_id) <= 256 or not isinstance(event["data"], dict):
                    return 400
                created = timestamp(event["createdAt"])
                if abs(now - created) > WINDOW:
                    continue
                to = event["data"].get("to")
                if isinstance(to, str):
                    to = [to]
                if not isinstance(to, list) or not all(isinstance(item, str) for item in to):
                    continue
                bots = {self.recipients[item] for item in to if item in self.recipients}
                if bots:
                    selected.append((hashlib.sha256(event_id.encode()).hexdigest(), max(now, created) + WINDOW, bots))
        except (ValueError, TypeError, RecursionError, OverflowError):
            return 400
        try:
            with self.transaction() as connection:
                connection.execute("DELETE FROM seen WHERE expires < ?", (now,))
                for digest, expires, bots in selected:
                    added = connection.execute("INSERT OR IGNORE INTO seen VALUES (?, ?)", (digest, expires)).rowcount
                    if not added:
                        continue
                    for bot in sorted(bots):
                        connection.execute("INSERT INTO queue (bot,id,at,due) VALUES (?,?,?,?) ON CONFLICT(bot) DO UPDATE SET dirty=CASE WHEN inflight=1 THEN 1 ELSE dirty END", (bot, uuid.uuid4().hex, utc_time(now), now))
            return 204
        except (sqlite3.Error, OSError):
            return 503

    def take(self):
        now = self.clock()
        with self.transaction() as connection:
            blocked = connection.execute("SELECT max(value) FROM metadata WHERE name IN ('blocked_until','startup_wait')").fetchone()[0]
            if blocked is not None and now < blocked:
                return None
            connection.execute("DELETE FROM attempts WHERE at <= ?", (now - HOUR,))
            for bot, identity, at in connection.execute("SELECT bot,id,at FROM queue WHERE due<=? AND inflight=0 ORDER BY due,bot", (now,)).fetchall():
                if bot not in self.bots:
                    connection.execute("DELETE FROM queue WHERE bot=?", (bot,))
                    continue
                count, last = connection.execute("SELECT count(*),max(at) FROM attempts WHERE bot=?", (bot,)).fetchone()
                account_count = connection.execute("SELECT count(*) FROM attempts WHERE budget='grok'").fetchone()[0]
                if count >= BOT_LIMIT or last is not None and now - last < SPACING or self.classes.get(bot) == "grok" and account_count >= ACCOUNT_LIMIT:
                    continue
                connection.execute("INSERT INTO attempts VALUES (?,?,?)", (bot, now, self.classes.get(bot, "other")))
                connection.execute("UPDATE queue SET inflight=1,dirty=0 WHERE bot=?", (bot,))
                return Wake(bot, identity, at)
        return None

    def finish(self, wake, category):
        if category not in CLASSES:
            raise Refused("4xx")
        now = self.clock()
        with self.transaction() as connection:
            row = connection.execute("SELECT retry,dirty FROM queue WHERE bot=? AND id=? AND inflight=1", (wake.bot, wake.id)).fetchone()
            if row is None:
                raise Refused("4xx")
            retry, dirty = row
            failing = connection.execute("SELECT reported FROM failures WHERE bot=?", (wake.bot,)).fetchone()
            if category == "ok":
                if failing and failing[0]:
                    connection.execute("INSERT INTO reports(bot,class,recovered) VALUES (?,?,1)", (wake.bot, "ok"))
                connection.execute("DELETE FROM failures WHERE bot=?", (wake.bot,))
                connection.execute("DELETE FROM queue WHERE bot=?", (wake.bot,))
                if dirty:
                    connection.execute("INSERT INTO queue(bot,id,at,due) VALUES (?,?,?,?)", (wake.bot, uuid.uuid4().hex, utc_time(now), now + SPACING))
            elif failing and failing[0]:
                connection.execute("UPDATE queue SET id=?,at=?,due=?,retry=0,inflight=0,dirty=0 WHERE bot=?", (uuid.uuid4().hex, utc_time(now), now + HOUR, wake.bot))
            elif retry < len(RETRIES):
                connection.execute("UPDATE queue SET retry=retry+1,inflight=0,due=? WHERE bot=?", (now + RETRIES[retry], wake.bot))
            else:
                previous = connection.execute("SELECT streak,reported FROM failures WHERE bot=?", (wake.bot,)).fetchone() or (0, 0)
                streak, reported = previous[0] + 1, previous[1]
                if streak >= 3 and not reported:
                    connection.execute("INSERT INTO reports(bot,class,recovered) VALUES (?,?,0)", (wake.bot, category))
                    reported = 1
                connection.execute("INSERT OR REPLACE INTO failures VALUES (?,?,?)", (wake.bot, streak, reported))
                connection.execute("DELETE FROM queue WHERE bot=?", (wake.bot,))
                if reported:
                    connection.execute("INSERT INTO queue(bot,id,at,due) VALUES (?,?,?,?)", (wake.bot, uuid.uuid4().hex, utc_time(now), now + HOUR))

    def reports(self):
        with self.transaction() as connection:
            return [{"id": identity, "bot": bot, "class": category, "recovered": bool(recovered)} for identity, bot, category, recovered in connection.execute("SELECT id,bot,class,recovered FROM reports ORDER BY id")]

    def acknowledge_report(self, identity):
        with self.transaction() as connection:
            connection.execute("DELETE FROM reports WHERE id=?", (identity,))


def dispatch(wake, directory="/run/qd-wake"):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(30)
        connection.connect(str(Path(directory) / (wake.bot + ".sock")))
        connection.sendall(json.dumps(wake.as_dict(), separators=(",", ":")).encode() + b"\n")
        response = connection.makefile("rb")
        with response:
            raw = response.readline(64)
        category = raw.decode("ascii").strip()
        if category not in CLASSES:
            raise Refused("4xx")
        return category


def read_exact(connection, count):
    raw = bytearray()
    while len(raw) < count:
        piece = connection.recv(count - len(raw))
        if not piece:
            raise ValueError
        raw.extend(piece)
    return bytes(raw)


def handle(connection, intake_uid, verifier):
    status = 400
    try:
        if peer_uid(connection) != intake_uid:
            status = 403
        else:
            connection.settimeout(10)
            magic, length, signature = HEADER.unpack(read_exact(connection, HEADER.size))
            if magic != b"QDW1" or length > MAX_BODY:
                status = 413 if length > MAX_BODY else 400
            else:
                raw = read_exact(connection, length)
                status = verifier.receive(raw, signature.decode("ascii"))
    except (ValueError, OSError, UnicodeError, struct.error):
        status = 400
    try:
        connection.sendall(str(status).encode("ascii") + b"\n")
    except OSError:
        pass


def serve(listener, intake_uid, verifier, stopped):
    listener.settimeout(1)
    while not stopped.is_set():
        try:
            connection, address = listener.accept()
        except TimeoutError:
            continue
        with connection:
            handle(connection, intake_uid, verifier)


def main():
    try:
        config = json_object(credential("recipients"))
        verifier = Verifier("/var/lib/qd-wake-verify/queue.sqlite", credential("inbound"), config["recipients"], classes=config["classes"])
        outbox = Outbox(source="wake-verify")
        intake_uid = pwd.getpwnam("qd-wake-intake").pw_uid
        stopped = threading.Event()
        with socket_listener() as listener:
            worker = threading.Thread(target=serve, args=(listener, intake_uid, verifier, stopped), daemon=True)
            worker.start()
            try:
                while True:
                    try:
                        flush_reports(verifier, outbox)
                    except OSError:
                        pass
                    journal_tick()
                    wake = verifier.take()
                    if wake is None:
                        time.sleep(1)
                        continue
                    try:
                        category = dispatch(wake)
                    except Refused as error:
                        category = error.category
                    except (TimeoutError, OSError):
                        category = "timeout"
                    verifier.finish(wake, category)
                    emit(wake.bot, category, failure=category != "ok")
            finally:
                stopped.set()
                worker.join(12)
    except Exception:
        emit("all", "4xx", failure=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
