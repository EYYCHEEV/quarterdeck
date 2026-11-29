from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

import copies
import qd_jmap


SENT = "$qd-copy-sent"
KEY_FILE = "qd-copier-key"
ROUND_SECONDS = 5
BACKLOG_AGE = timedelta(minutes=2)
EXPIRE_AGE = timedelta(minutes=10)
PAGE = 256
SET_LIMIT = 16
COPY_ROLES = ("first_bot", "second_bot", "captain", "reader", "copier")
DOMAIN_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z")
PROPERTIES = ["id", "from", "to", "subject", "receivedAt", "textBody", "bodyValues", "attachments", "keywords"]
JOURNAL_CLASSES = (
    "copy-sent",
    "copy-sent-unmarked",
    "copy-reconciled",
    "copy-skipped",
    "copy-refused",
    "copy-error",
    "copy-send-failed",
    "copy-destroy-failed",
    "copy-backlog",
    "copy-round-failed",
    "copy-expired",
    "copy-expire-failed",
    "copy-start-refused",
    "copy-start-failed",
    "copy-crashed",
)
FINISHED = frozenset({"copy-sent", "copy-sent-unmarked", "copy-reconciled", "copy-skipped", "copy-refused"})


@dataclass(frozen=True)
class Copy:
    subject: str
    text: str


class Refusal(Exception):
    pass


def journal_line(name: str, count: int) -> str:
    if name not in JOURNAL_CLASSES or not isinstance(count, int) or isinstance(count, bool) or count < 0:
        raise ValueError("not a journal class and count")
    return f"class={name} count={count}"


def journal(name: str, count: int) -> None:
    print(journal_line(name, count), flush=True)


def utc_date(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def received_at(email: dict[str, Any]) -> datetime:
    return datetime.fromisoformat(email["receivedAt"].replace("Z", "+00:00"))


def already_sent(email: dict[str, Any]) -> bool:
    return (email.get("keywords") or {}).get(SENT) is True


class JmapCopierMail:
    def __init__(self, jmap: qd_jmap.Jmap, reader: str) -> None:
        self.jmap = jmap
        identities, mailboxes = jmap.call(
            ("Identity/get", {"ids": None}),
            ("Mailbox/get", {"ids": None, "properties": ["id", "role"]}),
        )
        found = identities.get("list") or []
        if len(found) != 1:
            raise qd_jmap.MailFailed("the copier key must have exactly one sending identity")
        self.identity = found[0]["id"]
        self.address = found[0]["email"].lower()
        self.name, _, self.domain = self.address.partition("@")
        self.reader = f"{reader}@{self.domain}"
        roles = {box.get("role"): box["id"] for box in mailboxes.get("list") or []}
        try:
            self.inbox, self.drafts = roles["inbox"], roles["drafts"]
        except KeyError:
            raise qd_jmap.MailFailed("the copier account has no inbox or drafts mailbox") from None

    def _oldest(self, condition: dict[str, Any]) -> list[str]:
        [found] = self.jmap.call((
            "Email/query",
            {"filter": condition, "sort": [{"property": "receivedAt", "isAscending": True}], "limit": PAGE},
        ))
        return list(found.get("ids") or [])

    def originals(self) -> list[dict[str, Any]]:
        ids = self._oldest({"inMailbox": self.inbox})
        if not ids:
            return []
        [got] = self.jmap.call(("Email/get", {"ids": ids, "properties": PROPERTIES, "fetchTextBodyValues": True}))
        by_id = {email["id"]: email for email in got.get("list") or []}
        return [by_id[email_id] for email_id in ids if email_id in by_id]

    def send_to_reader(self, made: Copy, original_id: str) -> None:
        drafted, submitted = self.jmap.call(
            ("Email/set", {"create": {"copy": {
                "mailboxIds": {self.drafts: True},
                "keywords": {"$draft": True, "$seen": True},
                "from": [{"email": self.address}],
                "to": [{"email": self.reader}],
                "subject": made.subject,
                "messageId": [qd_jmap.message_id(self.name, f"copy:{original_id}", self.domain)],
                "bodyValues": {"text": {"value": made.text}},
                "textBody": [{"partId": "text", "type": "text/plain"}],
            }}}),
            ("EmailSubmission/set", {
                "create": {"send": {
                    "identityId": self.identity,
                    "emailId": "#copy",
                    "envelope": {"mailFrom": {"email": self.address}, "rcptTo": [{"email": self.reader}]},
                }},
                "onSuccessDestroyEmail": ["#send"],
            }),
        )
        sent = (submitted.get("created") or {}).get("send")
        if sent is None:
            draft = ((drafted.get("created") or {}).get("copy") or {}).get("id")
            if draft:
                self.destroy([draft])
            raise qd_jmap.MailFailed("the copy was not accepted for delivery")
        if sent.get("undoStatus") == "final":
            raise qd_jmap.MailFailed("the copy's recipient was refused")

    def mark_sent(self, original_id: str) -> None:
        [done] = self.jmap.call(("Email/set", {"update": {original_id: {f"keywords/{SENT}": True}}}))
        if original_id not in (done.get("updated") or {}):
            raise qd_jmap.MailFailed("the sent mark was not kept")

    def destroy(self, ids: list[str]) -> list[str]:
        destroyed: list[str] = []
        for start in range(0, len(ids), SET_LIMIT):
            [done] = self.jmap.call(("Email/set", {"destroy": ids[start : start + SET_LIMIT]}))
            destroyed.extend(done.get("destroyed") or [])
        return destroyed

    def destroy_older_than(self, cutoff: datetime) -> int:
        expired = 0
        while ids := self._oldest({"inMailbox": self.inbox, "before": utc_date(cutoff)}):
            destroyed = self.destroy(ids)
            expired += len(destroyed)
            if len(destroyed) < len(ids):
                break
        return expired


MakeCopy = Callable[[dict[str, Any]], Any]
Journal = Callable[[str, int], None]


def copy_one(mail: JmapCopierMail, make_copy: MakeCopy, email: dict[str, Any]) -> str:
    if already_sent(email):
        return "copy-reconciled"
    try:
        made = make_copy(email)
    except Refusal:
        return "copy-refused"
    except Exception:
        return "copy-error"
    if made is None:
        return "copy-skipped"
    if isinstance(made, Refusal) or (isinstance(made, type) and issubclass(made, Refusal)):
        return "copy-refused"
    if not isinstance(made, Copy):
        return "copy-error"
    try:
        mail.send_to_reader(made, email["id"])
    except qd_jmap.MailFailed:
        return "copy-send-failed"
    try:
        mail.mark_sent(email["id"])
    except qd_jmap.MailFailed:
        return "copy-sent-unmarked"
    return "copy-sent"


def copy_round(mail: JmapCopierMail, make_copy: MakeCopy, record: Journal, now: datetime) -> None:
    try:
        originals = mail.originals()
    except qd_jmap.MailFailed:
        record("copy-round-failed", 1)
        return
    counts = dict.fromkeys(JOURNAL_CLASSES, 0)
    finished = []
    for email in originals:
        if received_at(email) <= now - BACKLOG_AGE:
            counts["copy-backlog"] += 1
        outcome = copy_one(mail, make_copy, email)
        counts[outcome] += 1
        if outcome in FINISHED:
            finished.append(email["id"])
    if finished:
        try:
            destroyed = set(mail.destroy(finished))
        except qd_jmap.MailFailed:
            destroyed = set()
        counts["copy-destroy-failed"] = len(set(finished) - destroyed)
    for name in JOURNAL_CLASSES:
        if counts[name]:
            record(name, counts[name])


def expire_round(mail: JmapCopierMail, record: Journal, now: datetime) -> int:
    try:
        expired = mail.destroy_older_than(now - EXPIRE_AGE)
    except qd_jmap.MailFailed:
        record("copy-expire-failed", 1)
        return 1
    record("copy-expired", expired)
    return 0


def serve(
    mail: JmapCopierMail,
    make_copy: MakeCopy,
    record: Journal,
    clock: Callable[[], datetime],
    sleep: Callable[[float], None],
) -> None:
    while True:
        copy_round(mail, make_copy, record, clock())
        sleep(ROUND_SECONDS)


def valid_block(block: object) -> bool:
    if not isinstance(block, dict) or not {"mail_domain", *COPY_ROLES} <= set(block) <= {"mail_domain", "captain_side", *COPY_ROLES}:
        return False
    names = [block[role] for role in COPY_ROLES]
    domain = block["mail_domain"]
    return (
        all(isinstance(name, str) for name in names)
        and len(set(names)) == len(names)
        and isinstance(block.get("captain_side", True), bool)
        and isinstance(domain, str)
        and len(domain) <= 253
        and all(DOMAIN_LABEL.fullmatch(label) for label in domain.split("."))
    )


def copy_pairs(block: dict[str, Any]) -> tuple[tuple[str, str], ...]:
    first, second, captain = block["first_bot"], block["second_bot"], block["captain"]
    pairs = ((first, captain), (second, captain))
    if block.get("captain_side", True):
        pairs += ((captain, first), (captain, second))
    return pairs


def copy_rule(block: dict[str, Any]) -> copies.CopyConfig:
    return copies.CopyConfig(
        destination=block["reader"],
        copier=block["copier"],
        captain=block["captain"],
        pairs=copy_pairs(block),
        captain_side=block.get("captain_side", True),
        domain=block["mail_domain"],
    )


def rule_copier(rule: copies.CopyConfig) -> MakeCopy:
    def make_copy(email: dict[str, Any]) -> Copy | None:
        try:
            made = copies.copy_of(email, rule)
        except copies.Refused as refused:
            raise Refusal(refused.kind) from None
        if made is None:
            return None
        if not (
            isinstance(made, dict)
            and made.get("to") == rule.destination
            and isinstance(made.get("subject"), str)
            and isinstance(made.get("body"), str)
        ):
            raise ValueError("the copy rule answered another recipient or shape")
        return Copy(subject=made["subject"], text=made["body"])

    return make_copy


def is_the_copier(mail: JmapCopierMail, block: dict[str, Any]) -> bool:
    return mail.name == block["copier"] and mail.domain == block["mail_domain"]


def read_config(path: str) -> tuple[str, dict[str, Any], copies.CopyConfig]:
    with open(path, encoding="utf-8") as handle:
        value = json.load(handle)
    if not (
        isinstance(value, dict)
        and set(value) == {"format", "session", "copies"}
        and value["format"] == 1
        and isinstance(value["session"], str)
        and valid_block(value["copies"])
    ):
        raise ValueError("not a copier config")
    return qd_jmap.check_session_url(value["session"]), value["copies"], copy_rule(value["copies"])


def read_key(directory: str) -> qd_jmap.Credential:
    if not directory:
        raise ValueError("no credentials directory")
    descriptor = os.open(os.path.join(directory, KEY_FILE), os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    return qd_jmap.Credential.from_fd(descriptor)


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def main(argv: list[str] | None = None, environ=os.environ, transport=None) -> int:
    parser = argparse.ArgumentParser(prog="copier")
    parser.add_argument("--config", required=True)
    parser.add_argument("--expire", action="store_true")
    args = parser.parse_args(argv)
    try:
        session, block, rule = read_config(args.config)
        credential = read_key(environ.get("CREDENTIALS_DIRECTORY", ""))
    except (OSError, ValueError, qd_jmap.Refused, copies.Refused):
        journal("copy-start-refused", 1)
        return 2
    try:
        mail = JmapCopierMail(qd_jmap.Jmap(session, credential, transport or qd_jmap.HttpTransport()), block["reader"])
        if not is_the_copier(mail, block):
            journal("copy-start-refused", 1)
            return 2
        if args.expire:
            return expire_round(mail, journal, now_utc())
        serve(mail, rule_copier(rule), journal, now_utc, time.sleep)
    except qd_jmap.MailFailed:
        journal("copy-start-failed", 1)
        return 1
    except Exception:
        journal("copy-crashed", 1)
        return 1
    finally:
        credential.clear()
    return 0


if __name__ == "__main__":
    sys.exit(main())
