import argparse
import hashlib
import http.client
import ipaddress
import json
import os
import re
import ssl
import sys
import time
import urllib.parse
from datetime import datetime

NOTHING_NEW, REFUSED, MAIL_FAILED = 1, 2, 3
CHECK_EVERY_SECONDS = 5
PAGE = 256
MAX_KEY_BYTES = 4096
MAX_ANSWER_BYTES = 16 * 1024 * 1024
KEEP_IDLE_SECONDS = 2
TIMEOUT_SECONDS = 30
USER_AGENT = "Python-urllib/%d.%d" % sys.version_info[:2]
HANDLED = "qd-handled"
WORDS_HEADER = "X-QD-Words"
BOT_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
USING = ["urn:ietf:params:jmap:core", "urn:ietf:params:jmap:mail", "urn:ietf:params:jmap:submission"]
SESSION_URL_FIELDS = ("uploadUrl", "downloadUrl", "eventSourceUrl")
CAPTAIN = "captain"
CHAT_SCHEMA = "chat/1"
CLIENT_ID = re.compile(r"[A-Za-z0-9_-]{1,80}")
CHAT_CHUNK = 8


class Refused(Exception):
    pass


class MailFailed(Exception):
    pass


class Credential:
    __slots__ = ("_key",)

    def __init__(self, key):
        self._key = key

    @classmethod
    def from_fd(cls, fd):
        buffer, size = bytearray(MAX_KEY_BYTES + 1), 0
        try:
            with memoryview(buffer) as view:
                while size <= MAX_KEY_BYTES and (got := os.readv(fd, [view[size:]])):
                    size += got
            if size > MAX_KEY_BYTES:
                raise Refused("the key on the key pipe is too long")
            start, end = 0, size
            while start < end and buffer[start] in b" \t\r\n":
                start += 1
            while end > start and buffer[end - 1] in b" \t\r\n":
                end -= 1
            if start == end or any(not 0x21 <= buffer[i] <= 0x7E for i in range(start, end)):
                raise Refused("the key pipe must carry exactly one key")
            return cls(buffer[start:end])
        finally:
            os.close(fd)
            buffer[:] = bytes(len(buffer))

    def header(self):
        return b"Bearer " + self._key

    def clear(self):
        self._key[:] = bytes(len(self._key))
        del self._key[:]

    def __repr__(self):
        return "Credential(<hidden>)"

    __str__ = __repr__

    def __reduce__(self):
        raise TypeError("a credential cannot be copied out")


def check_session_url(url):
    parts = urllib.parse.urlsplit(url)
    if parts.username is not None or parts.password is not None:
        raise Refused("the session URL must not carry user information")
    if parts.scheme == "https":
        return url
    try:
        loopback = parts.scheme == "http" and ipaddress.ip_address(parts.hostname or "").is_loopback
    except ValueError:
        loopback = False
    if not loopback:
        raise Refused("the session URL must be HTTPS, or plain HTTP on a loopback address")
    return url


def origin(url):
    parts = urllib.parse.urlsplit(url)
    port = parts.port
    if port is None:
        port = {"https": 443, "http": 80}.get(parts.scheme)
    return parts.scheme, parts.hostname, port


def on_session_origin(session_url, url):
    parts = urllib.parse.urlsplit(url)
    return parts.username is None and parts.password is None and origin(url) == origin(session_url)


def same_origin_api(session_url, api_url):
    if not on_session_origin(session_url, api_url):
        raise MailFailed("Stalwart's session names an API on another origin; the key is not sent there")
    return api_url


def check_session_fields(session_url, session):
    for name in SESSION_URL_FIELDS:
        template = session.get(name)
        if template is None:
            continue
        try:
            prefix = template.partition("{")[0]
            fixed = prefix == template or "?" in prefix or bool(urllib.parse.urlsplit(prefix).path)
            on_origin = fixed and on_session_origin(session_url, urllib.parse.urljoin(session_url, prefix))
        except (AttributeError, TypeError, ValueError):
            on_origin = False
        if not on_origin:
            raise MailFailed(f"Stalwart's session names a {name} on another origin or with no fixed origin; "
                             "the key is not sent there")


class HttpTransport:
    connection = None
    target = None
    last_used = 0.0

    def __init__(self, clock=time.monotonic):
        self.clock = clock

    def __call__(self, method, url, headers, body=None):
        parts = urllib.parse.urlsplit(url)
        target = origin(url)
        if self.connection is None or target != self.target or self.clock() - self.last_used > KEEP_IDLE_SECONDS:
            self.close()
            self.connection, self.target = self.connect(parts), target
        selector = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
        try:
            self.connection.request(method, selector, body, {"User-Agent": USER_AGENT, **headers})
            answer = self.connection.getresponse()
            success = answer.status == 200
            data = answer.read(MAX_ANSWER_BYTES + 1) if success else b""
        except BaseException:
            self.close()
            raise
        if not success or len(data) > MAX_ANSWER_BYTES or not answer.isclosed():
            self.close()
        self.last_used = self.clock()
        return answer.status, data

    @staticmethod
    def connect(parts):
        if not parts.hostname or parts.scheme not in ("http", "https"):
            raise OSError("not a URL this client reaches")
        if parts.scheme == "https":
            return http.client.HTTPSConnection(parts.hostname, parts.port, timeout=TIMEOUT_SECONDS,
                                               context=ssl.create_default_context())
        return http.client.HTTPConnection(parts.hostname, parts.port, timeout=TIMEOUT_SECONDS)

    def close(self):
        if self.connection is not None:
            self.connection.close()
            self.connection = self.target = None

    def __del__(self):
        self.close()


class Jmap:
    def __init__(self, session_url, credential, transport):
        self.transport = transport
        self.credential = credential
        session = self.fetch("GET", check_session_url(session_url))
        try:
            api_url = urllib.parse.urljoin(session_url, session["apiUrl"])
            self.account = session["primaryAccounts"]["urn:ietf:params:jmap:mail"]
        except (KeyError, TypeError):
            raise MailFailed("Stalwart's session has no mail account for this key") from None
        self.api_url = same_origin_api(session_url, api_url)
        check_session_fields(session_url, session)

    def fetch(self, method, url, payload=None):
        headers = {"Accept": "application/json", "Authorization": self.credential.header()}
        body = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(payload).encode()
        try:
            status, data = self.transport(method, url, headers, body)
        except OSError as failure:
            raise MailFailed(f"could not reach Stalwart: {type(failure).__name__}") from None
        if len(data) > MAX_ANSWER_BYTES:
            raise MailFailed("Stalwart's answer was too large")
        if status != 200:
            raise MailFailed(f"Stalwart answered HTTP {status}")
        try:
            return json.loads(data)
        except ValueError:
            raise MailFailed("Stalwart's answer was not JSON") from None

    def call(self, *calls):
        answer = self.fetch("POST", self.api_url, {
            "using": USING,
            "methodCalls": [[name, {"accountId": self.account, **args}, f"c{n}"] for n, (name, args) in enumerate(calls)],
        })
        first = {}
        for name, args, call_id in answer.get("methodResponses", []):
            if name == "error":
                raise MailFailed(f"Stalwart refused a request: {args.get('type', 'unknown')}")
            first.setdefault(call_id, args)
        try:
            return [first[f"c{n}"] for n in range(len(calls))]
        except KeyError:
            raise MailFailed("Stalwart's answer is missing a method response") from None


def message_id(sender, key, domain):
    digest = hashlib.sha256(f"{sender}\0{key}".encode()).hexdigest()[:32]
    return f"qd.{digest}.{sender}@{domain}"


def words_digest(recipient, subject, body):
    return hashlib.sha256(f"{recipient}\0{subject}\0{body}".encode()).hexdigest()


def normal_body(text):
    return text.replace("\r\n", "\n")


def parse_time(received_at):
    return datetime.fromisoformat(received_at.replace("Z", "+00:00"))


def local_time(received_at):
    return parse_time(received_at).astimezone().isoformat(timespec="seconds")


def body_of(email):
    parts = [email.get("bodyValues", {}).get(p["partId"], {}).get("value", "") for p in email.get("textBody", [])]
    return normal_body("".join(parts))


def sender_of(email):
    return (email.get("from") or [{}])[0].get("email", "").partition("@")[0]


def _canonical_address(address):
    local, separator, domain = address.rpartition("@")
    if separator and domain.isascii():
        return local + separator + domain.lower()
    return address


def addresses_of(email, field):
    entries = email.get(field)
    if entries is None:
        return []
    if not isinstance(entries, list):
        return [""]
    addresses = []
    for entry in entries:
        address = entry.get("email") if isinstance(entry, dict) else None
        if not isinstance(address, str):
            addresses.append("")
            continue
        addresses.append(_canonical_address(address))
    return addresses


def _chat_origin(email):
    return addresses_of(email, "from"), addresses_of(email, "sender")


def _captain_chat_origin(email, subject, captain):
    if email.get("subject") != subject:
        return None
    origin = _chat_origin(email)
    from_addresses, sender = origin
    if from_addresses == [captain] and (not sender or sender == from_addresses):
        return origin
    return None


def is_chat(bot, subject, body):
    if subject != f"CHAT: {bot}":
        return False
    try:
        document = json.loads(body)
    except (ValueError, RecursionError):
        return False
    if not isinstance(document, dict):
        return False
    client_id = document.get("clientId")
    return (
        document.get("qd") == CHAT_SCHEMA
        and document.get("bot") == bot
        and isinstance(document.get("text"), str)
        and (client_id is None or (isinstance(client_id, str) and CLIENT_ID.fullmatch(client_id) is not None))
    )


class Mailbox:
    def __init__(self, jmap):
        self.jmap = jmap
        identities, mailboxes = jmap.call(("Identity/get", {"ids": None}),
                                          ("Mailbox/get", {"ids": None, "properties": ["id", "role"]}))
        if len(identities.get("list", [])) != 1:
            raise MailFailed("this key must have exactly one sending identity")
        self.identity = identities["list"][0]["id"]
        identity_address = identities["list"][0]["email"]
        self.address = identity_address.lower()
        self.bot, _, self.domain = self.address.partition("@")
        self._captain_address = _canonical_address(f"{CAPTAIN}@{identity_address.rpartition('@')[2]}")
        roles = {box.get("role"): box["id"] for box in mailboxes.get("list", [])}
        try:
            self.inbox_id, self.drafts, self.sent = roles["inbox"], roles["drafts"], roles["sent"]
        except KeyError as missing:
            raise MailFailed(f"this account has no {missing.args[0]} mailbox") from None

    def sent_copy(self, mail_id):
        in_sent = {"inMailbox": self.sent}
        [found] = self.jmap.call(("Email/query", {"filter": {"operator": "AND", "conditions": [
            in_sent, {"header": ["Message-ID", mail_id]}]}, "limit": 1}))
        if found.get("ids"):
            return found["ids"]
        [recent] = self.jmap.call(("Email/query", {"filter": in_sent, "limit": PAGE,
                                                    "sort": [{"property": "receivedAt", "isAscending": False}]}))
        if not recent.get("ids"):
            return []
        [got] = self.jmap.call(("Email/get", {"ids": recent["ids"], "properties": ["id", "messageId"]}))
        return [m["id"] for m in got.get("list", []) if first_id(m) == mail_id][:1]

    def inbox(self, pending_only, properties):
        flt = {"inMailbox": self.inbox_id}
        if pending_only:
            flt = {"operator": "AND", "conditions": [flt, {"notKeyword": HANDLED}]}
        emails, position = [], 0
        while True:
            [found] = self.jmap.call(("Email/query", {"filter": flt, "position": position, "limit": PAGE,
                                                      "sort": [{"property": "receivedAt", "isAscending": True}]}))
            ids = found.get("ids", [])
            if ids:
                [got] = self.jmap.call(("Email/get", {"ids": ids, "properties": properties,
                                                      "fetchTextBodyValues": "bodyValues" in properties}))
                by_id = {m["id"]: m for m in got.get("list", [])}
                emails.extend(by_id[i] for i in ids if i in by_id)
            if len(ids) < PAGE:
                return emails
            position += len(ids)

    def send(self, recipient, subject, body, key):
        if not subject.strip() or "\n" in subject or "\r" in subject:
            raise Refused("the subject must be one non-empty line")
        if not BOT_NAME.fullmatch(recipient):
            raise Refused("the recipient must be a Quarterdeck bot name")
        if not key or len(key) > 200:
            raise Refused("the resend key must be 1 to 200 characters")
        body = normal_body(body)
        mail_id, words = message_id(self.bot, key, self.domain), words_digest(recipient, subject, body)
        kept = self.sent_copy(mail_id)
        if kept:
            [got] = self.jmap.call(("Email/get", {"ids": kept[:1], "properties": [f"header:{WORDS_HEADER}:asText"]}))
            if [m.get(f"header:{WORDS_HEADER}:asText", "").strip() for m in got.get("list", [])] != [words]:
                raise Refused(f"{self.bot} already sent message {mail_id} with key {key!r} and other words; "
                              "that message is kept")
            return mail_id
        made, submitted = self.jmap.call(
            ("Email/set", {"create": {"m": {
                "mailboxIds": {self.drafts: True},
                "keywords": {"$draft": True, "$seen": True},
                "from": [{"email": self.address}],
                "to": [{"email": f"{recipient}@{self.domain}"}],
                "subject": subject,
                "messageId": [mail_id],
                f"header:{WORDS_HEADER}:asText": words,
                "bodyValues": {"b": {"value": body}},
                "textBody": [{"partId": "b", "type": "text/plain"}],
            }}}),
            ("EmailSubmission/set", {
                "create": {"s": {"identityId": self.identity, "emailId": "#m"}},
                "onSuccessUpdateEmail": {"#s": {f"mailboxIds/{self.drafts}": None, f"mailboxIds/{self.sent}": True,
                                                "keywords/$draft": None}},
            }),
        )
        if "s" not in submitted.get("created", {}):
            reason = submitted.get("notCreated", {}).get("s", {}).get("type", "unknown")
            raise MailFailed(f"Stalwart did not accept the message for delivery: {reason}")
        if submitted["created"]["s"].get("undoStatus") == "final":
            self.unsend(made["created"]["m"]["id"])
            raise MailFailed("Stalwart refused the recipient and queued nothing; nothing was delivered")
        return mail_id

    def unsend(self, email_id):
        [moved] = self.jmap.call(("Email/set", {"update": {email_id: {
            f"mailboxIds/{self.sent}": None, f"mailboxIds/{self.drafts}": True, "keywords/$draft": True}}}))
        if email_id not in (moved.get("updated") or {}):
            raise MailFailed("Stalwart refused the recipient, and the refused copy could not be moved out of Sent; "
                             "a resend with this key would wrongly pass as sent")

    def pending(self, after=None):
        emails = self.inbox(True, ["id", "messageId", "from", "sender", "subject", "receivedAt",
                                   "textBody", "bodyValues"])
        if after is not None:
            ids = [first_id(e) for e in emails]
            if after in ids:
                emails = emails[ids.index(after) + 1:]
            else:
                cursor = next((e for e in self.inbox(False, ["id", "messageId", "receivedAt"])
                               if first_id(e) == after), None)
                if cursor is None:
                    raise Refused(f"{self.bot}'s inbox has no message {after}")
                emails = [e for e in emails if e["receivedAt"] >= cursor["receivedAt"]]
        seen, messages = {}, []
        for email in emails:
            mail_id = first_id(email)
            if not mail_id:
                continue
            from_addresses = addresses_of(email, "from")
            sender_addresses = addresses_of(email, "sender")
            if mail_id in seen:
                message = seen[mail_id]
                message["mailIds"].append(email["id"])
                if message["from"] != from_addresses or message["senderHeader"] != sender_addresses:
                    message["copiesDiffer"] = True
                continue
            message = {
                "id": mail_id,
                "sender": sender_of(email),
                "recipient": self.bot,
                "subject": email.get("subject", ""),
                "body": body_of(email),
                "sent": local_time(email["receivedAt"]),
                "from": from_addresses,
                "senderHeader": sender_addresses,
                "mailIds": [email["id"]],
                "copiesDiffer": False,
                "recipientAddress": self.address,
            }
            seen[mail_id] = message
            messages.append(message)
        return messages

    def inbox_copies(self, mail_id, properties):
        [found] = self.jmap.call(("Email/query", {"filter": {"operator": "AND", "conditions": [
            {"inMailbox": self.inbox_id}, {"header": ["Message-ID", mail_id]}]}, "limit": PAGE}))
        ids = found.get("ids", [])
        if 0 < len(ids) < PAGE:
            copies = [e for e in self._email_page(ids, properties) if first_id(e) == mail_id]
            if copies:
                return copies
        return [e for e in self.inbox(False, properties) if first_id(e) == mail_id]

    def ack(self, mail_id):
        properties = ["id", "messageId", "keywords", "from", "sender", "subject"]
        copies = self.inbox_copies(mail_id, properties)
        if not copies:
            raise Refused(f"{self.bot}'s inbox has no message {mail_id}")
        subject, captain = f"CHAT: {self.bot}", self._captain_address
        remaining = iter(copies)
        origin = _captain_chat_origin(next(remaining), subject, captain)
        chat = origin is not None and all(_captain_chat_origin(email, subject, captain) == origin
                                          for email in remaining)
        if chat:
            recent_ids = self._newest_ids({"inMailbox": self.inbox_id}, 0)
            recent = self._email_page(recent_ids, properties) if recent_ids else ()
            chat = all(first_id(email) != mail_id or _captain_chat_origin(email, subject, captain) == origin
                       for email in recent)
        todo = [e["id"] for e in copies if not (e.get("keywords") or {}).get(HANDLED)]
        if todo:
            [done] = self.jmap.call(("Email/set", {"update": {c: {f"keywords/{HANDLED}": True} for c in todo}}))
            if set(done.get("updated") or {}) != set(todo):
                raise MailFailed("Stalwart did not mark every copy handled")
        return chat

    def _newest_ids(self, flt, position):
        [found] = self.jmap.call(("Email/query", {"filter": flt, "position": position, "limit": PAGE,
                                                  "sort": [{"property": "receivedAt", "isAscending": False}]}))
        return found.get("ids", [])

    def _email_page(self, ids, properties):
        if type(ids) is not list or any(not isinstance(i, str) for i in ids) or len(set(ids)) != len(ids):
            raise MailFailed("Stalwart returned malformed message ids")
        [got] = self.jmap.call(("Email/get", {"ids": ids, "properties": properties}))
        if not isinstance(got, dict):
            raise MailFailed("Stalwart returned a malformed Email/get answer")
        not_found = got.get("notFound", [])
        if type(not_found) is not list or not_found:
            raise MailFailed("Stalwart reported requested messages as not found")
        entries = got.get("list")
        if type(entries) is not list:
            raise MailFailed("Stalwart returned a malformed message list")
        by_id = {}
        for entry in entries:
            if not isinstance(entry, dict):
                raise MailFailed("Stalwart returned a malformed message entry")
            email_id = entry.get("id")
            if not isinstance(email_id, str) or email_id in by_id:
                raise MailFailed("Stalwart returned a missing or duplicate message id")
            by_id[email_id] = entry
        if set(by_id) != set(ids):
            raise MailFailed("Stalwart did not return every requested message")
        return [by_id[i] for i in ids]

    def _chat_pages(self, mailbox_id, properties, *indexed_conditions):
        in_mailbox = {"inMailbox": mailbox_id}
        recent_ids = self._newest_ids(in_mailbox, 0)
        if recent_ids:
            yield self._email_page(recent_ids, properties)
        if len(recent_ids) < PAGE:
            return

        recent = set(recent_ids)
        flt = {"operator": "AND", "conditions": [in_mailbox, *indexed_conditions]}
        position = 0
        while True:
            ids = self._newest_ids(flt, position)
            older = [mail_id for mail_id in ids if mail_id not in recent]
            if older:
                yield self._email_page(older, properties)
            if len(ids) < PAGE:
                return
            position += len(ids)

    def chat_bodies(self, emails):
        if not emails:
            return {}
        [got] = self.jmap.call(("Email/get", {"ids": [e["id"] for e in emails],
                                              "properties": ["id", "textBody", "bodyValues"],
                                              "fetchTextBodyValues": True}))
        return {m["id"]: body_of(m) for m in got.get("list", [])}

    def newest_reply(self):
        subject = f"CHAT: {self.bot}"
        captain = self._captain_address
        for page in self._chat_pages(self.sent, ["id", "to", "subject", "receivedAt"],
                                     {"to": captain}, {"subject": subject}):
            to_him = [e for e in page if e.get("subject") == subject and
                      captain in addresses_of(e, "to")]
            for start in range(0, len(to_him), CHAT_CHUNK):
                chunk = to_him[start:start + CHAT_CHUNK]
                bodies = self.chat_bodies(chunk)
                for email in chunk:
                    if is_chat(self.bot, subject, bodies.get(email["id"], "")):
                        return parse_time(email["receivedAt"])
        return None

    def owed(self):
        subject, captain = f"CHAT: {self.bot}", self._captain_address
        replied = self.newest_reply()
        asked, answered, recent = {}, set(), ()
        copy_headers = ["id", "messageId", "from", "sender"]
        for page in self._chat_pages(self.inbox_id, [*copy_headers, "subject", "receivedAt"],
                                     {"from": captain}, {"subject": subject}):
            if not recent:
                recent = page
            reached, from_him = False, []
            for email in page:
                mail_id = first_id(email)
                if replied is not None and parse_time(email["receivedAt"]) <= replied:
                    reached = True
                    answered.add(mail_id)
                elif mail_id and _captain_chat_origin(email, subject, captain) is not None:
                    from_him.append(email)
            bodies = self.chat_bodies(from_him)
            for email in from_him:
                mail_id = first_id(email)
                if is_chat(self.bot, subject, bodies.get(email["id"], "")) and (
                        mail_id not in asked or parse_time(email["receivedAt"]) < parse_time(asked[mail_id]["receivedAt"])):
                    asked[mail_id] = email
            if reached:
                break
        for copy in recent:
            mail_id = first_id(copy)
            original = asked.get(mail_id)
            if original is not None and _chat_origin(copy) != _chat_origin(original):
                del asked[mail_id]
        still = []
        for mail_id, email in asked.items():
            if mail_id in answered:
                continue
            origin = _chat_origin(email)
            if all(_chat_origin(copy) == origin for copy in self.inbox_copies(mail_id, copy_headers)):
                still.append(email)
        return [{"id": first_id(email), "sent": local_time(email["receivedAt"])}
                for email in sorted(reversed(still), key=lambda email: parse_time(email["receivedAt"]))]


def first_id(email):
    return (email.get("messageId") or [None])[0]


def wait(mailbox, after, timeout, clock=time.monotonic, sleep=time.sleep):
    deadline = None if timeout is None else clock() + timeout
    while True:
        found = mailbox.pending(after)
        if found or (deadline is not None and clock() >= deadline):
            return found
        sleep(CHECK_EVERY_SECONDS)


def main(argv=None, transport=None):
    parser = argparse.ArgumentParser(prog="qd_jmap.py", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--session", required=True, help="Stalwart's JMAP session URL")
    parser.add_argument("--key-fd", type=int, required=True, help="file descriptor carrying the bot's key")
    commands = parser.add_subparsers(dest="command", required=True)
    sending = commands.add_parser("send", help="send one message; the body is read from stdin")
    sending.add_argument("--to", required=True)
    sending.add_argument("--subject", required=True)
    sending.add_argument("--key", required=True)
    waiting = commands.add_parser("wait", help="wait for pending messages after the cursor")
    waiting.add_argument("--after", help="the cursor: the last message id already seen")
    waiting.add_argument("--timeout", type=float, help="seconds to wait; without it, wait until a message comes")
    acking = commands.add_parser("ack", help="mark one message handled")
    acking.add_argument("id")
    args = parser.parse_args(argv)
    owned = transport is None
    transport = HttpTransport() if owned else transport
    credential = None
    try:
        credential = Credential.from_fd(args.key_fd)
        mailbox = Mailbox(Jmap(args.session, credential, transport))
        if args.command == "send":
            print(mailbox.send(args.to, args.subject, sys.stdin.read(), args.key), flush=True)
        elif args.command == "wait":
            found = wait(mailbox, args.after, args.timeout)
            for message in found:
                print(json.dumps(message, ensure_ascii=False), flush=True)
            return 0 if found else NOTHING_NEW
        else:
            mailbox.ack(args.id)
        return 0
    except Refused as refusal:
        print(f"qd-jmap: refused, nothing changed: {refusal}", file=sys.stderr)
        return REFUSED
    except MailFailed as failure:
        print(f"qd-jmap: {failure}", file=sys.stderr)
        return MAIL_FAILED
    finally:
        if owned:
            transport.close()
        if credential is not None:
            credential.clear()


if __name__ == "__main__":
    sys.exit(main())
