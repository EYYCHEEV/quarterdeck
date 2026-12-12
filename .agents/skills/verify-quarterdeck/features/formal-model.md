# The formal model

`formal/SpoolWaiterReceipts.tla` models the spool, the waiter, the hooks, the outbox and the home store receipts. `formal/SpoolWaiterReceiptsBroken.tla` is the same model with one planted bug, kept so that every run proves TLC still catches it.

## Sub-features

- Safety: `SingleWaiterPerGen`, `NoLostMessage`, `NoDuplicateConfirmedInGen`, `NoFalseReadOnFailedInv`, `MonotonicReceipts`, `OwedClearedOnlyWithDurableReply`, `MonotonicGen`, and the action property `NoOfferPastCap`.
- Liveness: `EventuallyDelivered`, `EventuallyResolvedOrFenced`, under the fairness listed in `formal/CODE_MAPPING.md`.
- `formal/SpoolWaiterReceiptsCap.cfg`: the same model with one more fault, the run in which an offer past the fence cap is reachable. About 55 s; not part of `check_static.py`.
- A table from every variable and action to its Python function.

## How to get to it (user POV)

A contributor who changes the order of a durable write, a hook rule or the waiter loop edits the model in the same pull request and reruns TLC.

## Driving it with the TLC runner

```sh
/data/poweruser/tools/tla/run-tlc formal/SpoolWaiterReceipts.tla -config SpoolWaiterReceipts.cfg -metadir /tmp/qd-tlc; echo "exit $?"
/data/poweruser/tools/tla/run-tlc formal/SpoolWaiterReceiptsBroken.tla -config SpoolWaiterReceiptsBroken.cfg -metadir /tmp/qd-tlc; echo "exit $?"
python3 -B tools/ci/check_static.py --tlc
```

Proof: the first run prints `Model checking completed. No error has been found.` and `exit 0`; the second prints `Invariant OwedClearedOnlyWithDurableReply is violated`, a trace, and a non-zero exit; the third prints `check_static: tlc: ok`.

## Gotchas

- The runner starts a container with no network. It needs Docker and the pinned image already present.
- Give `-config` the bare `.cfg` name; TLC looks for it beside the `.tla`, and `formal/X.cfg` ends in `File not found` with exit `255`.
- Without `-metadir /tmp/qd-tlc` the runner fails under rootless Docker with `TLC could not make a directory /work/states/...` and exit `1`, before it reads the model.
- `check_static.py --all` skips TLC where the runner file does not exist; `--tlc` on its own fails closed there. Set `QD_TLC_RUNNER` to use another wrapper.
- A broken run that fails for another reason, such as a parse error, does not count. The check looks for `Invariant OwedClearedOnlyWithDurableReply is violated.`
- The `.tla` and `.cfg` files carry no comments; explanations live in `formal/CODE_MAPPING.md`.
