import html
import pathlib
import re
import secrets
from dataclasses import dataclass

from qd_cli.contracts import canonical_json
from qd_cli.delivery import recover_answers
from qd_cli.envelope import KIND_CHAT, encodable, reply_envelope, reply_id
from qd_cli.home import RichHome
from qd_cli.journal import Journal, JournalState
from qd_cli.media import MediaError, commit_attachments, staged_attachments
from qd_cli.reply import replayed_answers, resolve_answers, turn_candidates
from qd_cli.seat_dir import DirView, SeatDir
from qd_cli.sendq import find, flush, publish, refusal_of, reply_answers
from qd_cli.wire import CLIENT_ID, CLIENT_ID_RULE, MAX_ANSWERS, MAX_ATTACHMENTS, MAX_BODY_CHARS, MAX_QUOTE_CHARS

MAX_ENVELOPE_BYTES = 131_072
BLOCKQUOTE = re.compile(r"^(?:\s{0,3}>)+\s?")
FENCE_OPEN = re.compile(r"(`{3,}|~{3,})\s*(\S*)")
MERMAID_INFO = re.compile(r"[{.]*mermaid(?![a-z0-9])")
MERMAID_ENTITY = re.compile(r"(?<!&)#(\w+);")
MERMAID_HANDLERS = frozenset({"click", "callback"})
MERMAID_DIRECTIVE = "%%{"
UNESCAPE_ROUNDS = 3
MERMAID_HEAD = re.compile(r"[\s;:]")
MERMAID_KINDS = frozenset(
    {
        "C4Component",
        "C4Container",
        "C4Context",
        "C4Deployment",
        "C4Dynamic",
        "block-beta",
        "classDiagram",
        "erDiagram",
        "flowchart",
        "gantt",
        "gitGraph",
        "graph",
        "journey",
        "mindmap",
        "pie",
        "quadrantChart",
        "requirementDiagram",
        "sankey-beta",
        "sequenceDiagram",
        "stateDiagram",
        "stateDiagram-v2",
        "timeline",
        "xychart-beta",
    }
)
MERMAID_SCRIPT_MARKS = ("javascript:", "<script")


class ReplyError(Exception):
    pass


@dataclass(frozen=True)
class ReplyRequest:
    body: str
    to: tuple[str, ...] | None = None
    client_id: str | None = None
    quote_id: str | None = None
    quote_text: str | None = None
    attachments: tuple[pathlib.Path, ...] = ()
    require_target: bool = False


@dataclass(frozen=True)
class ReplyResult:
    client_id: str
    answers: tuple[str, ...]
    candidates: tuple[str, ...]
    flushed: bool


def mermaid_blocks(body: str) -> tuple[list[list[str]], bool]:
    blocks: list[list[str]] = []
    current: list[str] | None = None
    fence = ""
    for line in body.splitlines():
        stripped = BLOCKQUOTE.sub("", line).strip()
        if not fence:
            opened = FENCE_OPEN.match(stripped)
            if opened is not None and not (opened[1][0] == "`" and "`" in stripped[opened.end(1) :]):
                fence = opened[1]
                current = [] if MERMAID_INFO.match(opened[2].lower()) else None
        elif len(stripped) >= len(fence) and set(stripped) == {fence[0]}:
            if current is not None:
                blocks.append(current)
            fence, current = "", None
        elif current is not None:
            current.append(stripped)
    return blocks, current is not None


def mermaid_plain(line: str) -> str:
    plain = MERMAID_ENTITY.sub(lambda found: f"&{'#' if found[1].isdecimal() else ''}{found[1]};", line)
    for _ in range(UNESCAPE_ROUNDS):
        plain = html.unescape(plain)
    return "".join(char for char in plain.lower() if char.isprintable() and not char.isspace())


def mermaid_scripted(line: str) -> bool:
    if any(mark in mermaid_plain(line) for mark in MERMAID_SCRIPT_MARKS):
        return True
    return any(tokens[0].lower() in MERMAID_HANDLERS for tokens in map(str.split, line.split(";")) if tokens)


def mermaid_block_problem(block: list[str]) -> str | None:
    lines = [line for line in block if line]
    code = [line for line in lines if not line.startswith("%%")]
    if any(MERMAID_DIRECTIVE in line for line in lines):
        return "uses a directive"
    if any(mermaid_scripted(line) for line in code):
        return "uses a click handler or script"
    if not code:
        return "is empty"
    if MERMAID_HEAD.split(code[0], maxsplit=1)[0] not in MERMAID_KINDS:
        return "does not start with a diagram type"
    return None


def mermaid_problems(body: str) -> list[str]:
    blocks, unclosed = mermaid_blocks(body)
    problems = ["a mermaid block is not closed"] if unclosed else []
    if not blocks and not unclosed:
        problems.append("the body has no mermaid block")
    for number, block in enumerate(blocks, 1):
        problem = mermaid_block_problem(block)
        if problem is not None:
            problems.append(f"mermaid block {number} {problem}")
    return problems


def build_quote(view: DirView, msg_id: str, passage: str | None) -> dict[str, object]:
    source = next((item.envelope for item in view.items if item.envelope.id == msg_id), None)
    if source is not None and source.kind != KIND_CHAT:
        raise ReplyError(f"{msg_id} is a fleet notice; a reply quotes Captain messages only")
    if source is None and not passage:
        raise ReplyError(f"{msg_id} is no longer in the spool; pass the quoted words with --quote-text")
    text = source.text if passage is None and source is not None else passage or ""
    if not text.strip() or len(text) > MAX_QUOTE_CHARS or not encodable(text):
        raise ReplyError(f"the quoted words must be 1 to {MAX_QUOTE_CHARS} characters of well-formed text")
    if source is not None and text not in source.text:
        raise ReplyError(f"the quoted words are not in {msg_id}")
    return {"id": msg_id, "text": text}


def choose_answers(candidates: list[str], request: ReplyRequest, view: DirView, state: JournalState) -> list[str]:
    to = None if request.to is None else list(request.to)
    if to is None and request.require_target and len(candidates) != 1:
        raise ReplyError(
            f"{len(candidates)} unanswered Captain messages were offered in this turn; "
            "name the ones this reply answers with --to"
        )
    answers = resolve_answers(candidates, to, view, state)
    if len(answers) > MAX_ANSWERS:
        raise ReplyError(f"a reply answers at most {MAX_ANSWERS} messages")
    return answers


def same_request(saved: dict[str, object], item: dict[str, object], explicit_targets: bool) -> bool:
    compared = ("body", "attachments", "quote", "answers") if explicit_targets else ("body", "attachments", "quote")
    return all(saved.get(key) == item.get(key) for key in compared)


def checked_words(request: ReplyRequest) -> str:
    body = request.body.rstrip()
    if not body and not request.attachments:
        raise ReplyError("the reply needs words or an attachment")
    if not encodable(body) or len(body) > MAX_BODY_CHARS:
        raise ReplyError(f"the reply needs well-formed text of at most {MAX_BODY_CHARS} characters")
    if len(request.attachments) > MAX_ATTACHMENTS:
        raise ReplyError(f"a reply carries at most {MAX_ATTACHMENTS} attachments")
    return body


def checked_client_id(given: str | None) -> str:
    client_id = given or f"c-{secrets.token_hex(8)}"
    if CLIENT_ID.fullmatch(client_id) is None:
        raise ReplyError(CLIENT_ID_RULE)
    return client_id


def reply(seat: SeatDir, journal: Journal, home: RichHome, request: ReplyRequest, at_unix: int) -> ReplyResult:
    body = checked_words(request)
    client_id = checked_client_id(request.client_id)
    item_id = reply_id(client_id)
    to = None if request.to is None else list(request.to)
    try:
        with staged_attachments(seat.private_dir(seat.queue), request.attachments) as staged, seat.mutex():
            state = journal.load()
            recover_answers(seat, journal, state)
            gen, view = seat.read_gen(), seat.list_spool()
            candidates = turn_candidates(state, gen, view)
            queued = find(seat, item_id)
            published = None if queued is None else queued.path
            if queued is None and (client_id in state.replies or state.answers_of(client_id)):
                answers = replayed_answers(state, client_id, body, to, seat.seat_id)
            else:
                answers = choose_answers(candidates, request, view, state)
                item = reply_envelope(body, client_id, answers, seat.seat_id, gen, at_unix)
                if staged:
                    item["attachments"] = [entry.attachment.as_json() for entry in staged]
                if request.quote_id is not None:
                    item["quote"] = build_quote(view, request.quote_id, request.quote_text)
                if queued is not None:
                    if not same_request(queued.raw, item, to is not None):
                        raise ReplyError(f"client id {client_id} already names a different unsent reply")
                    answers = reply_answers(queued.raw)
                elif len(canonical_json(item).encode("utf-8")) > MAX_ENVELOPE_BYTES:
                    raise ReplyError(
                        f"the reply is larger than {MAX_ENVELOPE_BYTES} bytes; attach long content as a file"
                    )
                else:
                    commit_attachments(seat.queue, staged)
                    published = publish(seat, item)
    except MediaError as error:
        raise ReplyError(str(error)) from error
    refusal = refusal_of(seat, flush(seat, journal, home), item_id, published)
    if refusal is not None:
        raise ReplyError(
            f"the home store refused this reply ({refusal}); it answers nothing and is kept under refused/"
        )
    return ReplyResult(
        client_id=client_id,
        answers=tuple(answers),
        candidates=tuple(candidates),
        flushed=find(seat, item_id) is None,
    )
