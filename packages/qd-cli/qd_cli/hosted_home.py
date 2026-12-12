import contextlib
import datetime
import hashlib
import json
import os
import pathlib
import re
import urllib.parse
from collections.abc import Mapping
from typing import Any

from qd_cli.contracts import canonical_json
from qd_cli.envelope import KIND_RECEIPT, KIND_REPLY, chat_envelope
from qd_cli.home import (
    HOME_SOCK_ENV,
    HOME_URL_ENV,
    HomeDeferredError,
    HomeRefusedError,
    HomeStoreError,
    RichHome,
    StoredMedia,
)
from qd_cli.httpwire import LINK_ERRORS, HttpBody, HttpCall, Secret, check_origin, http_call, origin_of, read_secret
from qd_cli.media import read_chunks
from qd_cli.media_upload import MediaFacts, MediaUploadError, upload_media
from qd_cli.mime import SNIFF_BYTES, sniff_mime
from qd_cli.seat_dir import DIR_MODE, FILE_MODE, SeatDir, fsync_dir
from qd_cli.seat_socket import SeatSocketHome
from qd_cli.sockline import reject_constant
from qd_cli.wire import (
    CHAT_SCHEMA,
    CLIENT_ID,
    KIND_CARD,
    KIND_MAIL_ACK,
    WireConfigError,
    card_of,
    hosted_card,
    hosted_chat,
    seat_chat,
)

Json = dict[str, Any]
Call = tuple[str, Json]

USING = ["urn:ietf:params:jmap:core", "urn:ietf:params:jmap:mail", "urn:ietf:params:jmap:submission"]
MAIL_CAPABILITY = "urn:ietf:params:jmap:mail"
HANDLED = "qd-handled"
WORDS_PROPERTY = "header:X-QD-Words:asText"
UNDO_PENDING = "pending"
PAGE = 256
CHAT_SENDER = "captain"
CHAT_PROPERTIES = ["id", "messageId", "from", "sender", "subject", "receivedAt", "textBody", "bodyValues"]
CHAT_EXTRAS = ("attachments", "forwardedFrom", "quote")
OLDEST_FIRST = [{"isAscending": True, "property": "receivedAt"}]
RECEIPT_ROUTE = "/bot/chat/receipt"
REFUSED_STATUSES = frozenset({400, 422})
DEFERRED_STATUSES = frozenset({404, 409, 413})
REFUSED_DRAFTS = frozenset({"invalidEmail", "invalidProperties"})
ACCOUNT_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
ADDRESS = re.compile(r"[^\s@]{1,64}@[^\s@]{1,255}")
TOKEN_FILE_ENV = "QD_BOT_TOKEN_FILE"
JMAP_URL_ENV = "QD_JMAP_SESSION_URL"
JMAP_KEY_FILE_ENV = "QD_JMAP_KEY_FILE"
CAPTAIN_ENV = "QD_CAPTAIN"


def message_id(sender: str, key: str, domain: str) -> str:
    digest = hashlib.sha256(f"{sender}\0{key}".encode()).hexdigest()[:32]
    return f"qd.{digest}.{sender}@{domain}"


def words_digest(recipient: str, subject: str, body: str) -> str:
    return hashlib.sha256(f"{recipient}\0{subject}\0{body}".encode()).hexdigest()


def judge(status: int, what: str) -> None:
    if 200 <= status < 300:
        return
    if status in REFUSED_STATUSES:
        raise HomeRefusedError(f"{what} answered HTTP {status}")
    if status in DEFERRED_STATUSES:
        raise HomeDeferredError(f"{what} answered HTTP {status}")
    raise HomeStoreError(f"{what} answered HTTP {status}")


def parsed_object(data: bytes, what: str) -> Json:
    try:
        answer = json.loads(data, parse_constant=reject_constant)
    except (ValueError, RecursionError) as error:
        raise HomeStoreError(f"{what}'s answer was not JSON") from error
    if not isinstance(answer, dict):
        raise HomeStoreError(f"{what}'s answer was not a JSON object")
    return answer


def objects(value: object, what: str) -> list[Json]:
    if not isinstance(value, list) or not all(isinstance(entry, dict) for entry in value):
        raise HomeStoreError(f"the mail server's {what} is malformed")
    return value


def member(args: Json, group: str, key: str) -> Json | None:
    held = args.get(group)
    entry = held.get(key) if isinstance(held, dict) else None
    return entry if isinstance(entry, dict) else None


def addresses(value: object) -> list[str] | None:
    if value is None:
        return []
    if not isinstance(value, list):
        return None
    found: list[str] = []
    for entry in value:
        email = entry.get("email") if isinstance(entry, dict) else None
        if not isinstance(email, str):
            return None
        found.append(email.lower())
    return found


def text_body(mail: Json) -> str:
    parts = mail.get("textBody")
    words: list[str] = []
    for part in parts if isinstance(parts, list) else []:
        part_id = part.get("partId") if isinstance(part, dict) else None
        held = member(mail, "bodyValues", part_id) if isinstance(part_id, str) else None
        value = None if held is None else held.get("value")
        if isinstance(value, str):
            words.append(value)
    return "".join(words)


def received_unix(value: object) -> int | None:
    try:
        received = datetime.datetime.fromisoformat(value) if isinstance(value, str) else None
        return None if received is None or received.tzinfo is None else int(received.timestamp())
    except (ValueError, OverflowError):
        return None


def file_facts(path: pathlib.Path, name: str) -> MediaFacts:
    digest = hashlib.sha256()
    head = b""
    size = 0
    try:
        for chunk in read_chunks(path):
            if not size:
                head = chunk[:SNIFF_BYTES]
            digest.update(chunk)
            size += len(chunk)
    except OSError as error:
        raise HomeRefusedError(f"the attachment bytes are missing ({type(error).__name__})") from error
    return MediaFacts(digest.hexdigest(), size, sniff_mime(head, name))


class BotRoutes:
    def __init__(self, base_url: str, token: Secret, call: HttpCall = http_call) -> None:
        check_origin(base_url)
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.call = call

    def _post(self, route: str, headers: Mapping[str, str], body: HttpBody) -> bytes:
        sent = {"Authorization": self.token.bearer(), **headers}
        try:
            status, data = self.call("POST", self.base_url + route, sent, body)
        except LINK_ERRORS as error:
            raise HomeStoreError(f"the home store is not reachable ({type(error).__name__})") from error
        judge(status, "the home store")
        return data

    def receipt(self, item: Mapping[str, object]) -> None:
        body = canonical_json(dict(item)).encode("utf-8")
        self._post(RECEIPT_ROUTE, {"Content-Type": "application/json"}, body)

    def put_media(self, path: pathlib.Path, name: str | None = None) -> StoredMedia:
        media = file_facts(path, path.name if name is None else name)
        try:
            stored = upload_media(self._post, self.call, media, read_chunks(path), {})
        except MediaUploadError as error:
            raise HomeStoreError(str(error)) from error
        answer = parsed_object(stored, "the media store")
        sha256, mime, size = answer.get("sha256"), answer.get("mime"), answer.get("size")
        if not isinstance(sha256, str) or not isinstance(mime, str) or type(size) is not int:
            raise HomeStoreError("the media store's answer is malformed")
        return StoredMedia(sha256=sha256, mime=mime, size_bytes=size)


class RefusedCopies:
    def __init__(self, directory: pathlib.Path) -> None:
        self.directory = directory

    def _marker(self, mail_id: str, email_id: str) -> pathlib.Path:
        return self.directory / hashlib.sha256(f"{mail_id}\0{email_id}".encode()).hexdigest()

    def add(self, mail_id: str, email_id: str) -> None:
        self.directory.mkdir(mode=DIR_MODE, exist_ok=True)
        flags = os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC
        os.close(os.open(self._marker(mail_id, email_id), flags, FILE_MODE))
        fsync_dir(self.directory)
        fsync_dir(self.directory.parent)

    def holds(self, mail_id: str, email_id: str) -> bool:
        return self._marker(mail_id, email_id).exists()

    def drop(self, mail_id: str, email_id: str) -> None:
        self._marker(mail_id, email_id).unlink(missing_ok=True)


class JmapMail:
    def __init__(
        self, session_url: str, key: Secret, captain: str, refused: RefusedCopies, call: HttpCall = http_call
    ) -> None:
        check_origin(session_url)
        if ACCOUNT_NAME.fullmatch(captain) is None and ADDRESS.fullmatch(captain) is None:
            raise WireConfigError(f"{CAPTAIN_ENV} must be the Captain's account name or mail address")
        self.session_url = session_url
        self.key = key
        self.captain = captain
        self.refused = refused
        self.call = call
        self.api_url = ""
        self.account = ""
        self.identity = ""
        self.address = ""
        self.bot = ""
        self.domain = ""
        self.boxes: dict[str, str] = {}
        self.pulled: dict[str, Json | None] = {}

    def _fetch(self, method: str, url: str, payload: Json | None = None) -> Json:
        headers = {"Accept": "application/json", "Authorization": self.key.bearer()}
        body = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(payload).encode("utf-8")
        try:
            status, data = self.call(method, url, headers, body)
        except LINK_ERRORS as error:
            raise HomeStoreError(f"could not reach the mail server ({type(error).__name__})") from error
        if status != 200:
            raise HomeStoreError(f"the mail server answered HTTP {status}")
        return parsed_object(data, "the mail server")

    def _calls(self, *calls: Call) -> list[Json]:
        named = [[name, {"accountId": self.account, **args}, f"c{number}"] for number, (name, args) in enumerate(calls)]
        answer = self._fetch("POST", self.api_url, {"using": USING, "methodCalls": named})
        responses = answer.get("methodResponses")
        first: dict[str, Json] = {}
        for response in responses if isinstance(responses, list) else []:
            if not isinstance(response, list) or len(response) != 3:
                raise HomeStoreError("the mail server's answer holds a malformed method response")
            name, args, call_id = response
            if not isinstance(args, dict) or not isinstance(call_id, str):
                raise HomeStoreError("the mail server's answer holds a malformed method response")
            if name == "error":
                raise HomeStoreError(f"the mail server could not run a request: {args.get('type', 'unknown')}")
            first.setdefault(call_id, args)
        try:
            return [first[f"c{number}"] for number in range(len(calls))]
        except KeyError as error:
            raise HomeStoreError("the mail server's answer is missing a method response") from error

    def connect(self) -> None:
        if self.identity:
            return
        session = self._fetch("GET", self.session_url)
        accounts = session.get("primaryAccounts")
        account = accounts.get(MAIL_CAPABILITY) if isinstance(accounts, dict) else None
        api_url, same_origin = "", False
        with contextlib.suppress(ValueError):
            api_url = urllib.parse.urljoin(self.session_url, str(session.get("apiUrl", "")))
            same_origin = origin_of(api_url) == origin_of(self.session_url)
        if not isinstance(account, str) or not same_origin:
            raise HomeStoreError("the mail session has no mail account on the session's own origin")
        self.api_url, self.account = api_url, account
        identities, mailboxes = self._calls(
            ("Identity/get", {"ids": None}), ("Mailbox/get", {"ids": None, "properties": ["id", "role"]})
        )
        found = objects(identities.get("list"), "identity list")
        held = objects(mailboxes.get("list"), "mailbox list")
        roles = {box["role"]: box.get("id") for box in held if isinstance(box.get("role"), str)}
        boxes = {role: roles.get(role) for role in ("inbox", "drafts", "sent")}
        if len(found) != 1 or not all(isinstance(box, str) for box in boxes.values()):
            raise HomeStoreError("the mail account needs one sending identity and inbox, drafts and sent mailboxes")
        self.address = str(found[0].get("email", "")).lower()
        self.bot, _, self.domain = self.address.partition("@")
        self.boxes = {role: str(box) for role, box in boxes.items()}
        self.identity = str(found[0].get("id", ""))

    def recipient(self) -> str:
        return self.captain if "@" in self.captain else f"{self.captain}@{self.domain}"

    def _find(self, role: str, mail_id: str) -> list[str]:
        conditions = [{"inMailbox": self.boxes[role]}, {"header": ["Message-ID", mail_id]}]
        [found] = self._calls(("Email/query", {"filter": {"operator": "AND", "conditions": conditions}, "limit": PAGE}))
        ids = found.get("ids")
        if not isinstance(ids, list):
            raise HomeStoreError("the mail server's search answer is malformed")
        return [str(email_id) for email_id in ids]

    def _same_words(self, email_id: str, words: str) -> bool:
        [got] = self._calls(("Email/get", {"ids": [email_id], "properties": [WORDS_PROPERTY]}))
        kept = objects(got.get("list"), "mail list")
        if len(kept) != 1:
            raise HomeStoreError("the mail server's answer does not hold the kept message")
        return str(kept[0].get(WORDS_PROPERTY, "")).strip() == words

    def _unsend(self, mail_id: str, stranded: list[str]) -> None:
        if not stranded:
            return
        drafts, sent = self.boxes["drafts"], self.boxes["sent"]
        back = {f"mailboxIds/{sent}": None, f"mailboxIds/{drafts}": True, "keywords/$draft": True}
        [moved] = self._calls(("Email/set", {"update": dict.fromkeys(stranded, back)}))
        updated = moved.get("updated")
        taken = [email_id for email_id in stranded if isinstance(updated, dict) and email_id in updated]
        for email_id in taken:
            self.refused.drop(mail_id, email_id)
        if len(taken) < len(stranded):
            raise HomeStoreError(
                "the mail server refused the recipient, and the refused copy could not be moved out of Sent"
            )

    def send(self, subject: str, body: str, key: str) -> None:
        self.connect()
        recipient = self.recipient()
        mail_id = message_id(self.bot, key, self.domain)
        words = words_digest(recipient, subject, body)
        kept = self._find("sent", mail_id)
        stranded = [email_id for email_id in kept if self.refused.holds(mail_id, email_id)]
        self._unsend(mail_id, stranded)
        delivered = [email_id for email_id in kept if email_id not in stranded]
        if delivered:
            if not self._same_words(delivered[0], words):
                raise HomeRefusedError(
                    "the mail server already holds a different message under this id; that message is kept"
                )
            return
        drafts, sent = self.boxes["drafts"], self.boxes["sent"]
        draft = {
            "mailboxIds": {drafts: True},
            "keywords": {"$draft": True, "$seen": True},
            "from": [{"email": self.address}],
            "to": [{"email": recipient}],
            "subject": subject,
            "messageId": [mail_id],
            WORDS_PROPERTY: words,
            "bodyValues": {"b": {"value": body}},
            "textBody": [{"partId": "b", "type": "text/plain"}],
        }
        moved = {f"mailboxIds/{drafts}": None, f"mailboxIds/{sent}": True, "keywords/$draft": None}
        made, submitted = self._calls(
            ("Email/set", {"create": {"m": draft}}),
            (
                "EmailSubmission/set",
                {
                    "create": {"s": {"identityId": self.identity, "emailId": "#m"}},
                    "onSuccessUpdateEmail": {"#s": moved},
                },
            ),
        )
        created = member(submitted, "created", "s")
        if created is None:
            refusal = member(made, "notCreated", "m") or member(submitted, "notCreated", "s") or {}
            reason = str(refusal.get("type", "unknown"))
            failure = HomeRefusedError if reason in REFUSED_DRAFTS else HomeStoreError
            raise failure(f"the mail server did not accept the message for delivery: {reason}")
        if created.get("undoStatus") != UNDO_PENDING:
            email_id = (member(made, "created", "m") or {}).get("id")
            if isinstance(email_id, str):
                self.refused.add(mail_id, email_id)
                self._unsend(mail_id, [email_id])
            raise HomeStoreError(
                f"the mail server refused the recipient {recipient} and queued nothing; check {CAPTAIN_ENV}"
            )

    def chat(self, item: Mapping[str, object]) -> None:
        client_id = item.get("client_id")
        if not isinstance(client_id, str) or CLIENT_ID.fullmatch(client_id) is None:
            raise HomeRefusedError("the hosted home store would drop a reply under this client id")
        self.connect()
        body = canonical_json(hosted_chat(self.bot, item))
        self.send(f"CHAT: {self.bot}", body, f"{KIND_REPLY}:{client_id}")

    def card(self, item: Mapping[str, object]) -> None:
        self.connect()
        card = card_of(item)
        if not str(card.get("id", "")).startswith(f"{self.bot}-"):
            raise HomeRefusedError(f"a card from {self.bot} needs an id that starts with {self.bot}-")
        self.send(f"CARD: {card.get('title')}", canonical_json(hosted_card(item)), f"card:{card.get('id')}:rev1")

    def ack(self, mail_id: str) -> None:
        self.connect()
        copies = self._find("inbox", mail_id)
        if not copies:
            raise HomeRefusedError(f"{self.bot}'s inbox has no message {mail_id}")
        [done] = self._calls(("Email/set", {"update": {copy: {f"keywords/{HANDLED}": True} for copy in copies}}))
        updated = done.get("updated")
        if done.get("notUpdated") or not isinstance(updated, dict) or set(updated) != set(copies):
            raise HomeStoreError("the mail server did not mark every copy handled")

    def _captain_chat(self, mail: Json) -> Json | None:
        captain = self.recipient().lower()
        if mail.get("subject") != f"CHAT: {self.bot}" or addresses(mail.get("from")) != [captain]:
            return None
        if addresses(mail.get("sender")) not in ([], [captain]):
            return None
        try:
            document = json.loads(text_body(mail), parse_constant=reject_constant)
        except (ValueError, RecursionError):
            return None
        if not isinstance(document, dict) or document.get("qd") != CHAT_SCHEMA or document.get("bot") != self.bot:
            return None
        ids, text, sent_at = mail.get("messageId"), document.get("text"), received_unix(mail.get("receivedAt"))
        mail_id = ids[0] if isinstance(ids, list) and ids else None
        if not isinstance(mail_id, str) or not isinstance(text, str) or sent_at is None:
            return None
        extras = {key: document[key] for key in CHAT_EXTRAS if key in document}
        return seat_chat({**chat_envelope(mail_id, CHAT_SENDER, text, sent_at), **extras})

    def fetch(self) -> list[Json]:
        self.connect()
        chats: dict[str, Json] = {}
        position = 0
        while True:
            page = {"filter": {"inMailbox": self.boxes["inbox"]}, "limit": PAGE, "position": position}
            [found] = self._calls(("Email/query", {**page, "sort": OLDEST_FIRST}))
            ids = found.get("ids")
            if not isinstance(ids, list) or not all(isinstance(email_id, str) for email_id in ids):
                raise HomeStoreError("the mail server's search answer is malformed")
            unread = [email_id for email_id in ids if email_id not in self.pulled]
            if unread:
                wanted = {"fetchTextBodyValues": True, "ids": unread, "properties": CHAT_PROPERTIES}
                [got] = self._calls(("Email/get", wanted))
                for mail in objects(got.get("list"), "mail list"):
                    email_id = mail.get("id")
                    if isinstance(email_id, str):
                        self.pulled[email_id] = self._captain_chat(mail)
            for email_id in ids:
                chat = self.pulled.get(email_id)
                if chat is not None:
                    chats.setdefault(str(chat["id"]), chat)
            if len(ids) < PAGE:
                return list(chats.values())
            position += len(ids)


class HostedHome:
    def __init__(self, bot: BotRoutes, mail: JmapMail) -> None:
        self.bot = bot
        self.mail = mail

    def fetch(self) -> list[dict[str, object]]:
        return self.mail.fetch()

    def send(self, item: Mapping[str, object]) -> None:
        kind = item.get("kind")
        if kind == KIND_RECEIPT:
            self.bot.receipt(item)
        elif kind == KIND_REPLY:
            self.mail.chat(item)
        elif kind == KIND_CARD:
            self.mail.card(item)
        elif kind == KIND_MAIL_ACK:
            self.mail.ack(str(item.get("mail_id")))
        else:
            raise HomeRefusedError(f"the hosted home store takes no {kind}")

    def put_media(self, name: str, path: pathlib.Path) -> StoredMedia:
        return self.bot.put_media(path, name)


def required(env: Mapping[str, str], name: str, needed_by: str) -> str:
    configured = env.get(name, "")
    if not configured:
        raise WireConfigError(f"{needed_by} needs {name}")
    return configured


def rich_home_from(env: Mapping[str, str], seat: SeatDir) -> RichHome | None:
    url = env.get(HOME_URL_ENV, "")
    if url:
        token = read_secret(pathlib.Path(required(env, TOKEN_FILE_ENV, HOME_URL_ENV)))
        session = required(env, JMAP_URL_ENV, HOME_URL_ENV)
        key = read_secret(pathlib.Path(required(env, JMAP_KEY_FILE_ENV, JMAP_URL_ENV)))
        captain = required(env, CAPTAIN_ENV, JMAP_URL_ENV)
        return HostedHome(BotRoutes(url, token), JmapMail(session, key, captain, RefusedCopies(seat.unsent)))
    sock = env.get(HOME_SOCK_ENV, "")
    if not sock:
        return None
    token = read_secret(pathlib.Path(required(env, TOKEN_FILE_ENV, HOME_SOCK_ENV)))
    return SeatSocketHome(pathlib.Path(sock), seat.seat_id, token)
