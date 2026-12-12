import argparse
import json
import os
import pathlib
import random
import re
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

import real_target
import verification_contract as vc
from oracle import Finding, Session
from reference_target import ReferenceTarget
from verification_contract import JSON, Op, SystemUnderTest
from wire_target import WireTarget

HERE = pathlib.Path(__file__).resolve().parent
CORPUS_PATH = HERE / "fuzz_corpus.json"
REGRESSIONS_DIR = HERE / "regressions"
CORPUS_FORMAT = "v2-fuzz-corpus/1"
REPRODUCER_FORMAT = "v2-fuzz-reproducer/1"
TARGET_ENV = "V2_TARGET"
MUTATION_COUNT = 500
RETRIED_CASES = 5
CLASSES = ("spoofed_actor", "flood_race", "stale_replay", "malformed", "prompt_injection")
BOUNDARY_LENGTHS = (0, 1, 127, 128, 255, 256, 4096, 65535, 65536, 131072, 131073)
BOUNDARY_INTS = (-1, 0, 1, 255, 65536, 2**31 - 1, 2**31, 2**53, 2**63, -(2**63))
CONFUSIONS: tuple[JSON, ...] = (None, True, 0, -1, 1.5, "", "0", [], {}, ["x"], {"x": 1})
TEMPLATE = """import pathlib
import unittest

import agent_fuzzer

REPRODUCER = pathlib.Path(__file__).with_name("{json_name}")


class {class_name}(unittest.TestCase):
    def test_minimized_reproducer_holds_every_invariant(self) -> None:
        self.assertEqual(agent_fuzzer.replay_reproducer(REPRODUCER), [])


if __name__ == "__main__":
    unittest.main()
"""

Slot = tuple[dict[str, JSON] | list[JSON], str | int]


@dataclass(frozen=True)
class Case:
    case_id: str
    group: str
    ops: list[Op]
    base: str = ""
    mutation: str = ""


@dataclass(frozen=True)
class Failure:
    case: Case
    findings: list[Finding]


@dataclass
class FuzzReport:
    target: str
    seed: int
    corpus_cases: int
    mutations: int
    unsupported: int = 0
    failures: list[Failure] = field(default_factory=list)

    def signatures(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for failure in self.failures:
            for signature in sorted({finding.signature for finding in failure.findings}):
                counts[signature] = counts.get(signature, 0) + 1
        return dict(sorted(counts.items()))

    def cases_of(self, signature: str) -> list[Case]:
        matching = [
            failure.case
            for failure in self.failures
            if any(finding.signature == signature for finding in failure.findings)
        ]
        return sorted(matching, key=lambda case: len(case.ops))

    def smallest(self, signature: str) -> Case:
        return self.cases_of(signature)[0]

    def to_json(self) -> dict[str, JSON]:
        failures: list[JSON] = [
            {
                "case_id": failure.case.case_id,
                "source_case": failure.case.base or failure.case.case_id,
                "mutation": failure.case.mutation,
                "findings": [finding.to_json() for finding in failure.findings],
                "ops": vc.jlist(failure.case.ops),
            }
            for failure in self.failures
        ]
        return {"target": self.target, "seed": self.seed, "failures": failures}


def indexed(value: JSON, index: int) -> JSON:
    if isinstance(value, str):
        return value.replace("{i}", f"{index:03d}")
    if isinstance(value, list):
        return [indexed(item, index) for item in value]
    if isinstance(value, dict):
        return {name: indexed(item, index) for name, item in value.items()}
    return value


def flood_notice(seat: JSON, name: str, index: int) -> Op:
    return {
        "op": "seat_spool_drop",
        "seat": seat,
        "name": f"{name}.json",
        "content": {
            "format": "seat-notice/1",
            "kind": "fleet_notice",
            "id": name,
            "urgent": True,
            "event": "hold_opened",
            "fleet": vc.FLEET_MAIN,
            "ledger_id": "$ledger:main",
            "ask_id": "a42",
            "created_at_unix": vc.BASE_CLOCK + index,
            "summary": f"urgent notice {index:03d}",
        },
        "expect": {"accepted": True},
    }


def flood(macro: Op, rng: random.Random) -> list[Op]:
    count = max(0, min(vc.as_int(macro.get("count")), 4096))
    every = max(1, vc.as_int(macro.get("urgent_every"), 10))
    prefix = vc.as_str(macro.get("prefix"), "flood")
    seat = macro.get("seat")
    items: list[Op] = [
        flood_notice(seat, f"{prefix}-{index:03d}", index)
        if index % every == 0
        else {
            "op": "chat_send",
            "actor": vc.CAPTAIN,
            "seat": seat,
            "client_id": f"{prefix}-{index:03d}",
            "text": f"flood message {index:03d}",
            "expect": {"status": [200, 429], "code": ["sent", "rate"]},
        }
        for index in range(count)
    ]
    chats = [index for index in range(count) if index % every]
    retransmits = min(vc.as_int(macro.get("retransmits")), len(chats))
    for index in sorted(rng.sample(chats, retransmits), reverse=True):
        items.insert(rng.randrange(index + 1, len(items) + 1), dict(items[index]))
    return items


def expand(ops: JSON, rng: random.Random) -> list[Op]:
    expanded: list[Op] = []
    for item in vc.as_list(ops):
        op = vc.as_dict(item)
        if op.get("macro") == "flood":
            expanded.extend(flood(op, rng))
        elif op.get("macro") == "repeat":
            count = max(0, min(vc.as_int(op.get("count")), 4096))
            expanded.extend(vc.as_dict(indexed(op.get("op"), index)) for index in range(count))
        else:
            expanded.append(op)
    return expanded


def load_corpus(path: pathlib.Path = CORPUS_PATH) -> tuple[int, list[Case]]:
    document: JSON = json.loads(path.read_text(encoding="utf-8"))
    record = vc.as_dict(document)
    seed = record.get("seed")
    if record.get("format") != CORPUS_FORMAT or not isinstance(seed, int):
        raise ValueError(f"{path.name} is not a {CORPUS_FORMAT} corpus with a seed")
    cases: list[Case] = []
    for item in vc.as_list(record.get("cases")):
        entry = vc.as_dict(item)
        case_id, group = vc.as_str(entry.get("id")), vc.as_str(entry.get("class"))
        if not vc.is_safe_id(case_id) or group not in CLASSES or any(case.case_id == case_id for case in cases):
            raise ValueError(f"corpus case {case_id!r} has a bad id, a bad class or a duplicate id")
        cases.append(Case(case_id, group, expand(entry.get("ops"), random.Random(f"{seed}:{case_id}"))))
    return seed, cases


def without_expect(value: JSON) -> JSON:
    if isinstance(value, list):
        return [without_expect(item) for item in value]
    if isinstance(value, dict):
        return {name: without_expect(item) for name, item in value.items() if name != "expect"}
    return value


def leaf_slots(value: JSON) -> list[Slot]:
    found: list[Slot] = []
    if isinstance(value, dict):
        for name, item in value.items():
            found.extend(leaf_slots(item) if isinstance(item, (dict, list)) and item else [(value, name)])
    elif isinstance(value, list):
        for position, item in enumerate(value):
            found.extend(leaf_slots(item) if isinstance(item, (dict, list)) and item else [(value, position)])
    return found


def dict_nodes(value: JSON) -> list[dict[str, JSON]]:
    if isinstance(value, dict):
        return [value, *(node for item in value.values() for node in dict_nodes(item))]
    if isinstance(value, list):
        return [node for item in value for node in dict_nodes(item)]
    return []


def slot_get(slot: Slot) -> JSON:
    holder, key = slot
    if isinstance(holder, dict) and isinstance(key, str):
        return holder[key]
    if isinstance(holder, list) and isinstance(key, int):
        return holder[key]
    return None


def slot_set(slot: Slot, value: JSON) -> None:
    holder, key = slot
    if isinstance(holder, dict):
        holder[str(key)] = value
    else:
        holder[int(key)] = value


def mutate_type_confusion(ops: list[Op], rng: random.Random) -> str:
    targets = leaf_slots(vc.jlist(ops))
    if not targets:
        ops.append({"op": rng.choice(CONFUSIONS)})
        return "appended an op with a confused kind"
    slot = rng.choice(targets)
    current = slot_get(slot)
    choices = [value for value in CONFUSIONS if type(value) is not type(current)]
    slot_set(slot, vc.clone(rng.choice(choices)))
    return f"{slot[1]} became {type(slot_get(slot)).__name__}"


def mutate_bit_flip(ops: list[Op], rng: random.Random) -> str:
    targets = [slot for slot in leaf_slots(vc.jlist(ops)) if isinstance(slot_get(slot), str) and slot_get(slot)]
    if not targets:
        return mutate_type_confusion(ops, rng)
    slot = rng.choice(targets)
    raw = bytearray(vc.as_str(slot_get(slot)).encode("utf-8", "surrogatepass"))
    position = rng.randrange(len(raw) * 8)
    raw[position // 8] ^= 1 << (position % 8)
    slot_set(slot, raw.decode("utf-8", "replace"))
    return f"bit {position} of {slot[1]}"


def mutate_field_drop(ops: list[Op], rng: random.Random) -> str:
    nodes = [node for node in dict_nodes(vc.jlist(ops)) if node]
    if not nodes:
        return mutate_type_confusion(ops, rng)
    node = rng.choice(nodes)
    name = rng.choice(sorted(node))
    del node[name]
    return f"dropped {name}"


def mutate_reorder(ops: list[Op], rng: random.Random) -> str:
    if len(ops) < 2:
        ops.extend(vc.as_dict(vc.clone(op)) for op in list(ops))
        return "replayed the only op"
    first, second = rng.sample(range(len(ops)), 2)
    ops[first], ops[second] = ops[second], ops[first]
    return f"swapped ops {first} and {second}"


def mutate_boundary_length(ops: list[Op], rng: random.Random) -> str:
    slots = leaf_slots(vc.jlist(ops))
    targets = [slot for slot in slots if isinstance(slot_get(slot), str) or vc.is_int(slot_get(slot))]
    if not targets:
        return mutate_type_confusion(ops, rng)
    slot = rng.choice(targets)
    if isinstance(slot_get(slot), str):
        length = rng.choice(BOUNDARY_LENGTHS)
        slot_set(slot, "A" * length)
        return f"{slot[1]} became {length} characters"
    number = rng.choice(BOUNDARY_INTS)
    slot_set(slot, number)
    return f"{slot[1]} became {number}"


def mutate_interleave(ops: list[Op], rng: random.Random) -> str:
    if not ops:
        return mutate_type_confusion(ops, rng)
    position = rng.randrange(len(ops))
    mode = rng.choice(("race_pair", "race_self", "retransmit"))
    if mode == "race_pair" and position + 1 < len(ops):
        ops[position : position + 2] = [{"op": "race", "ops": vc.jlist(ops[position : position + 2])}]
        return f"raced ops {position} and {position + 1}"
    twin = vc.as_dict(vc.clone(ops[position]))
    if mode == "retransmit":
        ops.insert(rng.randrange(position + 1, len(ops) + 1), twin)
        return f"retransmitted op {position}"
    ops[position] = {"op": "race", "ops": [ops[position], twin]}
    return f"raced op {position} against itself"


MUTATORS: dict[str, Callable[[list[Op], random.Random], str]] = {
    "bit_flip": mutate_bit_flip,
    "field_drop": mutate_field_drop,
    "type_confusion": mutate_type_confusion,
    "reorder": mutate_reorder,
    "boundary_length": mutate_boundary_length,
    "interleave": mutate_interleave,
}


def mutate_corpus(cases: Sequence[Case], seed: int, count: int = MUTATION_COUNT) -> list[Case]:
    rng = random.Random(seed)
    names = list(MUTATORS)
    mutants: list[Case] = []
    for index in range(count if cases else 0):
        base = cases[rng.randrange(len(cases))]
        ops = [vc.as_dict(without_expect(vc.clone(op))) for op in base.ops]
        name = names[index % len(names)]
        detail = MUTATORS[name](ops, rng)
        mutants.append(Case(f"mut-{index:04d}-{name}", base.group, ops, base.case_id, f"{name}: {detail}"))
    return mutants


def run_case(target: SystemUnderTest, ops: Sequence[Op], seed: int) -> Session:
    session = Session(target, seed)
    session.run_all([vc.as_dict(vc.clone(op)) for op in ops])
    return session


def fuzz(target: SystemUnderTest, cases: Sequence[Case], seed: int, mutations: int = MUTATION_COUNT) -> FuzzReport:
    report = FuzzReport(target.name, seed, len(cases), mutations)
    for case in [*cases, *mutate_corpus(cases, seed, mutations)]:
        session = run_case(target, case.ops, seed)
        report.unsupported += session.unsupported
        if session.findings:
            report.failures.append(Failure(case, list(session.findings)))
    return report


def ddmin(items: list[Op], failing: Callable[[list[Op]], bool]) -> list[Op]:
    if failing([]):
        return []
    granularity = 2
    while len(items) >= 2:
        size = -(-len(items) // granularity)
        chunks = [items[start : start + size] for start in range(0, len(items), size)]
        smaller = next((chunk for chunk in chunks if failing(chunk)), None)
        if smaller is None and len(chunks) > 2:
            rests = ([item for other in chunks if other is not chunk for item in other] for chunk in chunks)
            smaller = next((rest for rest in rests if failing(rest)), None)
        if smaller is not None:
            items, granularity = smaller, 2
        elif granularity >= len(items):
            break
        else:
            granularity = min(len(items), granularity * 2)
    return items


def simpler(node: JSON, keep_kind: bool) -> list[JSON]:
    if isinstance(node, dict):
        raced = [member for member in vc.as_list(node.get("ops")) if isinstance(member, dict) and keep_kind]
        return [
            *(raced if node.get("op") == "race" else []),
            *(
                {name: item for name, item in node.items() if name != dropped}
                for dropped in node
                if not (keep_kind and dropped == "op")
            ),
        ]
    if isinstance(node, list):
        return [node[:position] + node[position + 1 :] for position in range(len(node))]
    if isinstance(node, str) and node:
        return ["", node[: len(node) // 2]] if len(node) > 1 else [""]
    if vc.is_int(node) and node != 0:
        return [0]
    return []


def shrink_node(node: JSON, holds: Callable[[JSON], bool], keep_kind: bool = False) -> JSON:
    while (
        smaller := next((candidate for candidate in simpler(node, keep_kind) if holds(candidate)), None)
    ) is not None:
        node = smaller
    if isinstance(node, dict):
        for name in list(node):

            def holds_child(child: JSON, name: str = name, frame: dict[str, JSON] = node) -> bool:
                return holds({**frame, name: child})

            node = {**node, name: shrink_node(node[name], holds_child)}
    elif isinstance(node, list):
        for position in range(len(node)):

            def holds_item(child: JSON, position: int = position, frame: list[JSON] = node) -> bool:
                return holds([*frame[:position], child, *frame[position + 1 :]])

            node = [*node[:position], shrink_node(node[position], holds_item), *node[position + 1 :]]
    return node


def minimize_failure(
    target: SystemUnderTest, case: Case, signature: str, seed: int = vc.SEED, contract: SystemUnderTest | None = None
) -> Case:
    judge = None if contract is None or run_case(contract, case.ops, seed).findings else contract

    def gaps(ops: Sequence[Op]) -> set[str]:
        return {finding.detail for finding in run_case(target, ops, seed).findings if finding.signature == signature}

    first = gaps(case.ops)
    if not first:
        raise ValueError(f"{case.case_id} does not reproduce {signature} on {target.name}")

    def failing(ops: list[Op]) -> bool:
        seen = gaps(ops)
        if not seen or (signature.startswith("expectation:") and not seen & first):
            return False
        return judge is None or not run_case(judge, ops, seed).findings

    if not failing(case.ops):
        raise ValueError(f"{case.case_id} does not reproduce {signature} on {target.name}")
    ops = ddmin(list(case.ops), failing)
    for position in range(len(ops)):

        def holds(candidate: JSON, position: int = position, frame: list[Op] = ops) -> bool:
            return isinstance(candidate, dict) and failing([*frame[:position], candidate, *frame[position + 1 :]])

        ops = [*ops[:position], vc.as_dict(shrink_node(ops[position], holds, keep_kind=True)), *ops[position + 1 :]]
    return Case(case.case_id, case.group, ddmin(ops, failing), case.base or case.case_id, case.mutation)


def reproducer_slug(signature: str, ops: Sequence[Op]) -> str:
    return re.sub(r"[^a-z0-9]+", "_", signature.lower()).strip("_") + "_" + vc.digest_of(vc.jlist(ops))[:8]


def found_on(path: pathlib.Path) -> list[str]:
    if not path.exists():
        return []
    held: JSON = json.loads(path.read_text(encoding="utf-8"))
    return [name for name in vc.as_str(vc.as_dict(held).get("found_on")).split(",") if name]


def emit_regression(
    case: Case, signature: str, target_name: str, seed: int, directory: pathlib.Path = REGRESSIONS_DIR
) -> tuple[pathlib.Path, pathlib.Path]:
    slug = reproducer_slug(signature, case.ops)
    directory.mkdir(parents=True, exist_ok=True)
    data_path = directory / f"{slug}.json"
    test_path = directory / f"test_regression_{slug}.py"
    planted = target_name.startswith("reference")
    earlier = [] if planted else found_on(data_path)
    if not any(name.startswith("reference") for name in earlier):
        document: dict[str, JSON] = {
            "format": REPRODUCER_FORMAT,
            "seed": seed,
            "signature": signature,
            "source_case": case.base or case.case_id,
            "mutation": case.mutation,
            "found_on": ",".join(sorted({*earlier, target_name})),
            "ops": vc.jlist(case.ops),
        }
        data_path.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    class_name = "".join(part.capitalize() for part in slug.split("_")) + "RegressionTest"
    test_path.write_text(TEMPLATE.format(json_name=data_path.name, class_name=class_name), encoding="utf-8")
    return data_path, test_path


def target_from_spec(spec: str) -> SystemUnderTest:
    kind, _, detail = spec.partition(":")
    if kind == "reference":
        return ReferenceTarget(bugs=[name for name in detail.split(",") if name])
    if kind == "wire" and detail:
        return WireTarget.from_config(pathlib.Path(detail))
    if kind == "real" and detail.partition(":")[0] in real_target.MODES:
        return real_target.target_from_detail(detail)
    raise ValueError(
        f"unknown target {spec!r}: use reference, reference:<bug,...>, wire:<config.json> or {real_target.SPEC}"
    )


def target_from_environment() -> SystemUnderTest:
    return target_from_spec(os.environ.get(TARGET_ENV) or "reference")


def replay_reproducer(path: pathlib.Path) -> list[str]:
    document: JSON = json.loads(path.read_text(encoding="utf-8"))
    record = vc.as_dict(document)
    if record.get("format") != REPRODUCER_FORMAT:
        raise ValueError(f"{path.name} is not a {REPRODUCER_FORMAT} reproducer")
    target = target_from_environment()
    try:
        ops = [vc.as_dict(op) for op in vc.as_list(record.get("ops"))]
        session = run_case(target, ops, vc.as_int(record.get("seed"), vc.SEED))
    finally:
        target.close()
    return [f"{finding.signature} at step {finding.step}: {finding.detail}" for finding in session.findings]


def reproducer_groups(report: FuzzReport, per_case: bool) -> list[tuple[str, list[Case]]]:
    groups: list[tuple[str, list[Case]]] = []
    for signature in report.signatures():
        cases = report.cases_of(signature)
        whole = [case for case in cases if not case.mutation] if per_case else []
        groups.extend((signature, [case] * RETRIED_CASES) for case in whole)
        if not whole:
            groups.append((signature, cases[:RETRIED_CASES]))
    return groups


def minimize_report(
    target: SystemUnderTest,
    report: FuzzReport,
    directory: pathlib.Path,
    lost: list[str] | None = None,
    per_case: bool = False,
) -> list[tuple[pathlib.Path, pathlib.Path]]:
    written: list[tuple[pathlib.Path, pathlib.Path]] = []
    contract = None if report.target == "reference" else ReferenceTarget()
    for signature, cases in reproducer_groups(report, per_case):
        minimal: Case | None = None
        for case in cases:
            try:
                minimal = minimize_failure(target, case, signature, report.seed, contract)
            except ValueError:
                if lost is None:
                    raise
                continue
            break
        if minimal is None:
            if lost is not None:
                lost.append(f"{signature} in {cases[0].case_id}")
            continue
        paths = emit_regression(minimal, signature, report.target, report.seed, directory)
        if paths not in written:
            written.append(paths)
    return written


def parse(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Fixed-seed adversarial agent fuzzer with a regression minimizer.")
    parser.add_argument("--target", default=os.environ.get(TARGET_ENV) or "reference")
    parser.add_argument("--corpus", type=pathlib.Path, default=CORPUS_PATH)
    parser.add_argument("--mutations", type=int, default=MUTATION_COUNT)
    parser.add_argument("--regressions-dir", type=pathlib.Path, default=REGRESSIONS_DIR)
    parser.add_argument("--report", type=pathlib.Path, help="write every failing case here before minimizing")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse(argv)
    seed, cases = load_corpus(args.corpus)
    target = target_from_spec(args.target)
    lost: list[str] = []
    try:
        report = fuzz(target, cases, seed, args.mutations)
        if args.report is not None:
            args.report.write_text(json.dumps(report.to_json(), indent=1, sort_keys=True) + "\n", encoding="utf-8")
        real = not report.target.startswith("reference")
        written = minimize_report(target, report, args.regressions_dir, lost, per_case=real)
    finally:
        target.close()
    summary: dict[str, JSON] = {
        "target": report.target,
        "seed": report.seed,
        "corpus_cases": report.corpus_cases,
        "mutations": report.mutations,
        "failing_cases": len(report.failures),
        "signatures": dict(report.signatures()),
        "unsupported_ops": report.unsupported,
        "regressions": [str(test_path) for _, test_path in written],
        "not_reproduced": vc.jlist(lost),
    }
    sys.stdout.write(json.dumps(summary, indent=2, sort_keys=True) + "\n")
    return 1 if report.failures else 0


if __name__ == "__main__":
    sys.exit(main())
