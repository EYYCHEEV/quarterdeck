import pathlib
from typing import Protocol

import real_fleet
import real_hosted
import real_local
import verification_contract as vc
from browser_surface import browser_command
from verification_contract import JSON, Op, Reply
from wire_target import WireTarget, config_from_json

HERE = pathlib.Path(__file__).resolve().parent
MODES = ("local", "hosted")
BROWSERS = ("chromium", "webkit")
SPEC = "real:<local|hosted>[:<chromium|webkit>]"
NOT_STARTED = "the real stack has not been reset yet"


class Stack(Protocol):
    def reset(self, seed: int) -> None: ...

    def apply(self, op: Op) -> Reply | None: ...

    def observe(self) -> dict[str, JSON]: ...

    def close(self) -> None: ...

    def wire_config(self) -> dict[str, JSON]: ...


class Borrowed:
    def __init__(self, stack: Stack) -> None:
        self._stack = stack

    def reset(self, seed: int) -> None:
        del seed

    def apply(self, op: Op) -> Reply | None:
        return self._stack.apply(op)

    def observe(self) -> dict[str, JSON]:
        return self._stack.observe()

    def close(self) -> None:
        return


def missing() -> list[str]:
    needed = {
        "the built app (apps/quarterdeck/dist/index.html)": real_local.BUNDLE / "index.html",
        "the sfleet checkout (V3_SFLEET_CHECKOUT)": real_fleet.SFLEET_CHECKOUT / "sfleet",
    }
    return [name for name, path in needed.items() if not path.exists()]


def build_stack(mode: str, patient: bool = False) -> Stack:
    if mode == "local":
        return real_local.LocalStack(patient=patient)
    if mode == "hosted":
        return real_hosted.HostedStack()
    raise ValueError(f"unknown real mode {mode!r}: use {SPEC}")


class RealTarget:
    def __init__(self, mode: str, browser: str = "", patient: bool = False) -> None:
        if browser and browser not in BROWSERS:
            raise ValueError(f"unknown browser {browser!r}: use {SPEC}")
        absent = missing()
        if absent:
            raise RuntimeError("the real target needs " + " and ".join(absent))
        self._mode = mode
        self._browser = browser
        self._stack = build_stack(mode, patient)
        self._wire: WireTarget | None = None

    @property
    def name(self) -> str:
        return f"real:{self._mode}"

    @property
    def parallel(self) -> bool:
        return True

    def reset(self, seed: int) -> None:
        self._drop()
        self._stack.reset(seed)
        document = self._stack.wire_config()
        if self._browser:
            document = {**document, "browser": vc.jlist(browser_command(self._browser))}
        self._wire = WireTarget(config_from_json(document, HERE), control=Borrowed(self._stack))

    def apply(self, op: Op) -> Reply:
        return self._live().apply(op)

    def observe(self) -> dict[str, JSON]:
        return self._live().observe()

    def close(self) -> None:
        self._drop()
        self._stack.close()

    def _live(self) -> WireTarget:
        if self._wire is None:
            raise RuntimeError(NOT_STARTED)
        return self._wire

    def _drop(self) -> None:
        wire, self._wire = self._wire, None
        if wire is not None:
            wire.close()


def target_from_detail(detail: str) -> RealTarget:
    mode, _, browser = detail.partition(":")
    return RealTarget(mode, browser)
