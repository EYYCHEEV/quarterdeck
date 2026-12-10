from dataclasses import dataclass

from qd_cli.delivery import finish_offer, flush_outbox, gc_spool, owed_ids, record, recover_answers
from qd_cli.envelope import KIND_CHAT, KIND_NOTICE, STATE_READ, receipt_id, reply_envelope
from qd_cli.home import INLINE_FLUSH_S, HomeStore, send_within
from qd_cli.journal import ANSWER, Journal, JournalState
from qd_cli.seat_dir import DirView, SeatDir, SeatError


@dataclass(frozen=True)
class ReplyResult:
    client_id: str
    answers: tuple[str, ...]
    candidates: tuple[str, ...]
    flushed: bool


def turn_candidates(state: JournalState, gen: int, view: DirView) -> list[str]:
    turn_id = state.open_turns.get(gen)
    chats = {item.envelope.id for item in view.items if item.envelope.kind == KIND_CHAT}
    offered = (offer.msg_id for offer in state.offers if offer.gen == gen and offer.turn_id == turn_id)
    return list(dict.fromkeys(msg_id for msg_id in offered if msg_id in chats and msg_id not in state.answered))


def resolve_answers(candidates: list[str], to: list[str] | None, view: DirView, state: JournalState) -> list[str]:
    if to is None:
        return candidates if len(candidates) == 1 else []
    notices = {item.envelope.id for item in view.items if item.envelope.kind == KIND_NOTICE} | state.done
    named = sorted(notices.intersection(to))
    if named:
        raise SeatError(f"{', '.join(named)} is a fleet notice; a reply answers Captain messages only")
    return list(dict.fromkeys(to))


def flush_inline(seat: SeatDir, journal: Journal, home: HomeStore, ids: set[str]) -> bool:
    return flush_outbox(seat, journal, lambda item: send_within(home, item, INLINE_FLUSH_S), ids)


def reply(
    seat: SeatDir,
    journal: Journal,
    home: HomeStore,
    body: str,
    to: list[str] | None,
    client_id: str,
    at_unix: int,
) -> ReplyResult:
    with seat.mutex():
        state = journal.load()
        recover_answers(seat, journal, state)
        gen = seat.read_gen()
        view = seat.list_spool()
        candidates = turn_candidates(state, gen, view)
        answers = resolve_answers(candidates, to, view, state)
        envelope = reply_envelope(body, client_id, answers, seat.seat_id, gen, at_unix)
        seat.publish_outbox(envelope)
        for msg_id in answers:
            record(journal, state, ANSWER, gen, msg_id, client_id)
        gc_spool(seat, state)
    flushed = flush_inline(seat, journal, home, {str(envelope["id"])})
    return ReplyResult(client_id=client_id, answers=tuple(answers), candidates=tuple(candidates), flushed=flushed)


def mark_read(seat: SeatDir, journal: Journal, msg_ids: list[str], at_unix: int) -> list[str]:
    with seat.mutex():
        state = journal.load()
        gen = seat.read_gen()
        spooled = {item.envelope.id: item.envelope for item in seat.list_spool().items}
        missing = [msg_id for msg_id in msg_ids if msg_id not in spooled]
        for msg_id in msg_ids:
            if msg_id in spooled:
                finish_offer(seat, journal, state, gen, spooled[msg_id], at_unix)
        gc_spool(seat, state)
    return missing


def flush_reads(seat: SeatDir, journal: Journal, home: HomeStore, msg_ids: list[str]) -> bool:
    return flush_inline(seat, journal, home, {receipt_id(STATE_READ, msg_id) for msg_id in msg_ids})


def owed(seat: SeatDir, journal: Journal) -> list[str]:
    with seat.mutex():
        state = journal.load()
        recover_answers(seat, journal, state)
        return owed_ids(seat.list_spool(), state)
