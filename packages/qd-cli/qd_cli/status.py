from qd_cli.delivery import owed_ids, wake_items
from qd_cli.envelope import KIND_REPLY
from qd_cli.journal import Journal
from qd_cli.procinfo import ProcessTable, is_alive
from qd_cli.seat_dir import SeatDir

BEAT_STALE_S = 15.0
WAITER_UP = "up"
WAITER_DOWN = "down"
WAITER_UNCONFIRMED = "unconfirmed"
WAITER_RESTARTING = "restarting"


def waiter_health(grace_active: bool, armed: bool, failed: bool, owner_alive: bool, confirmed: bool) -> str:
    if grace_active:
        return WAITER_RESTARTING
    if not armed or failed or not owner_alive:
        return WAITER_DOWN
    return WAITER_UP if confirmed else WAITER_UNCONFIRMED


def seat_status(seat: SeatDir, journal: Journal, table: ProcessTable, now_unix: float) -> dict[str, object]:
    gen = seat.read_gen()
    owner = seat.read_owner()
    probe = seat.probe_lock()
    grace = seat.read_grace()
    state = journal.load()
    spool = seat.list_spool()
    outbox = seat.list_outbox()
    pending = wake_items(spool, state, gen)
    beat = seat.beat_mtime()
    beat_age = None if beat is None else max(0.0, now_unix - beat)
    owner_alive = owner is not None and is_alive(table, owner.pid, owner.start_time)
    armed = probe.held and probe.meta is not None and probe.meta.gen == gen
    failed = seat.arm_failed()
    grace_active = grace is not None and now_unix < grace.until_unix
    unconfirmed = sorted(state.wake_unconfirmed(gen))
    confirmed = beat_age is not None and beat_age <= BEAT_STALE_S and not unconfirmed
    replies = sum(1 for item in outbox.items if item.envelope.kind == KIND_REPLY)
    waiter = waiter_health(grace_active, armed, failed, owner_alive, confirmed)
    return {
        "arm_failed": failed,
        "beat_age_s": None if beat_age is None else round(beat_age, 3),
        "format": "seat-status/1",
        "gen": gen,
        "grace": None
        if grace is None
        else {"active": grace_active, "reason": grace.reason, "until_unix": grace.until_unix},
        "lock": {
            "current_gen": armed,
            "gen": None if probe.meta is None else probe.meta.gen,
            "held": probe.held,
            "pid": None if probe.meta is None else probe.meta.pid,
        },
        "outbox": {"receipts": len(outbox.items) - replies, "replies": replies, "total": len(outbox.items)},
        "owed": owed_ids(spool, state),
        "owner": None
        if owner is None
        else {"alive": owner_alive, "pid": owner.pid, "runtime": owner.runtime, "start_time": owner.start_time},
        "recovery": f"qd seat arm --seat {seat.seat_id}" if waiter == WAITER_DOWN else None,
        "seat_id": seat.seat_id,
        "spool": {
            "invalid": spool.invalid,
            "pending": len(pending),
            "total": len(spool.items),
            "urgent": sum(1 for item in pending if item.envelope.urgent),
        },
        "waiter": waiter,
        "wake_unconfirmed": unconfirmed,
    }
