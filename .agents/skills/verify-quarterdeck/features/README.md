# Feature map

One file per feature a seat runtime or a contributor can reach. Each says what the feature is, how a user gets to it, how to drive it with the `qd` command, and what goes wrong.

| Feature | File | Proven by |
|---|---|---|
| Message delivery through the spool and hooks | [seat-delivery.md](seat-delivery.md) | `offer`, then `read` or `done`, in the journal |
| The single waiter and seat health | [waiter.md](waiter.md) | One lock holder, count-only wake line, truthful `qd seat status` |
| Replies, read marks and owed messages | [reply-owed.md](reply-owed.md) | Reply file in `outbox/` before the `answer` line; `qd owed` |
| Contracts and static checks | [static-checks.md](static-checks.md) | `check_static.py` passes clean and fails on a planted bad example |
| The formal model | [formal-model.md](formal-model.md) | TLC passes the model and fails the broken one |

Add a file here when you add a command or a hook event. Keep the four headings.
