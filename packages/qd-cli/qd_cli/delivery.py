from collections.abc import Callable, Container, Mapping

from qd_cli.envelope import KIND_CHAT, KIND_NOTICE, KIND_REPLY, STATE_READ, Envelope, receipt_envelope, reply_digest
from qd_cli.home import HomeDeferredError, HomeRefusedError, HomeStoreError
from qd_cli.journal import ANSWER, DONE, READ, REPLY, Journal, JournalState
from qd_cli.seat_dir import DirView, Published, SeatDir

Send = Callable[[Mapping[str, object]], None]


def record(journal: Journal, state: JournalState, verb: str, gen: int, *args: str) -> None:
    journal.append(verb, gen, *args)
    state.apply(verb, gen, list(args))


def resolved(envelope: Envelope, state: JournalState) -> bool:
    if envelope.kind == KIND_CHAT:
        return envelope.id in state.answered
    return envelope.id in state.done


def pending_items(view: DirView, state: JournalState, gen: int) -> list[Published]:
    handled = state.offered_in(gen) | state.read_in(gen) | state.capped_ids(gen)
    return [item for item in view.items if not resolved(item.envelope, state) and item.envelope.id not in handled]


def wake_items(view: DirView, state: JournalState, gen: int) -> list[Published]:
    retry = state.retry_ids(gen)
    return [*pending_items(view, state, gen), *(item for item in view.items if item.envelope.id in retry)]


def owed_ids(view: DirView, state: JournalState) -> list[str]:
    return [
        item.envelope.id
        for item in view.items
        if item.envelope.kind == KIND_CHAT and not resolved(item.envelope, state)
    ]


def record_reply_answers(journal: Journal, state: JournalState, reply: Envelope) -> None:
    if reply.kind != KIND_REPLY:
        return
    if reply.client_id not in state.replies:
        record(journal, state, REPLY, reply.gen, reply.client_id, reply_digest(reply.text, reply.seat_id))
    for msg_id in reply.answers:
        if reply.client_id not in state.answered.get(msg_id, set()):
            record(journal, state, ANSWER, reply.gen, msg_id, reply.client_id)


def recover_answers(seat: SeatDir, journal: Journal, state: JournalState) -> None:
    for item in seat.list_outbox().items:
        record_reply_answers(journal, state, item.envelope)


def flush_outbox(seat: SeatDir, journal: Journal, send: Send, only: Container[str] | None = None) -> bool:
    view = seat.list_outbox()
    queued = [item for item in view.items if only is None or item.envelope.id in only]
    complete = True
    for item in queued:
        copies = [copy.path for copy in view.shadowed if copy.envelope.id == item.envelope.id]
        try:
            send(item.envelope.raw)
        except HomeRefusedError:
            if item.envelope.kind == KIND_REPLY:
                complete = False
                continue
            seat.set_aside(item.path)
            for path in copies:
                seat.remove_published(path)
            continue
        except HomeDeferredError:
            complete = False
            continue
        except HomeStoreError:
            return False
        if item.envelope.kind == KIND_REPLY:
            with seat.mutex():
                record_reply_answers(journal, journal.load(), item.envelope)
        seat.remove_published(item.path)
        for path in copies:
            seat.remove_published(path)
    return complete


def confirm_read(seat: SeatDir, journal: Journal, state: JournalState, gen: int, msg_id: str, at_unix: int) -> None:
    if (gen, msg_id) in state.read:
        return
    receipt = receipt_envelope(STATE_READ, msg_id, seat.seat_id, gen, at_unix)
    if receipt["id"] not in {item.envelope.id for item in seat.list_outbox().items}:
        seat.publish_outbox(receipt)
    record(journal, state, READ, gen, msg_id)


def finish_offer(
    seat: SeatDir, journal: Journal, state: JournalState, gen: int, envelope: Envelope, at_unix: int
) -> None:
    if envelope.kind == KIND_NOTICE:
        if envelope.id not in state.done:
            record(journal, state, DONE, gen, envelope.id)
        return
    confirm_read(seat, journal, state, gen, envelope.id, at_unix)


def gc_spool(seat: SeatDir, state: JournalState) -> int:
    view = seat.list_spool()
    removable = [item for item in (*view.items, *view.shadowed) if resolved(item.envelope, state)]
    for item in removable:
        seat.remove_published(item.path)
    return len(removable)
