"""Let independent work run side by side, and make conflicting work wait its turn."""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass

from esxifreemcp.errors import EsxiError


@dataclass(eq=False)
class _Hold:
    exclusive: frozenset[str]
    shared: frozenset[str]
    what: str


class Locks:
    """Named locks. All the names of one operation are taken together or not at all."""

    def __init__(self, wait: float = 30) -> None:
        self.wait = wait
        self._holds: list[_Hold] = []
        self._changed = threading.Condition()

    def _blocker(self, exclusive: frozenset[str], shared: frozenset[str]) -> _Hold | None:
        for hold in self._holds:
            if exclusive & (hold.exclusive | hold.shared) or shared & hold.exclusive:
                return hold
        return None

    @contextmanager
    def hold(
        self,
        what: str,
        exclusive: tuple[str, ...] = (),
        shared: tuple[str, ...] = (),
        wait: float | None = None,
    ) -> Iterator[None]:
        mine = _Hold(frozenset(exclusive), frozenset(shared), what)
        end = time.monotonic() + (self.wait if wait is None else wait)
        with self._changed:
            while blocker := self._blocker(mine.exclusive, mine.shared):
                left = end - time.monotonic()
                if left <= 0:
                    raise EsxiError(f"busy: '{blocker.what}' is still running, try again later")
                self._changed.wait(left)
            self._holds.append(mine)
        try:
            yield
        finally:
            with self._changed:
                self._holds.remove(mine)
                self._changed.notify_all()


class Cache:
    """Answers identical questions once.

    Questions asked at the same moment share one answer, which stays valid for a few
    seconds. Any change forgets all answers, including those still on their way.
    """

    def __init__(self, seconds: float = 3) -> None:
        self.seconds = seconds
        self._guard = threading.Lock()
        self._generation = 0
        self._answers: dict[str, tuple[int, float, str]] = {}
        self._asking: dict[str, threading.Lock] = {}

    def forget(self) -> None:
        with self._guard:
            self._generation += 1
            self._answers.clear()

    def _known(self, key: str) -> str | None:
        with self._guard:
            entry = self._answers.get(key)
            if entry and entry[0] == self._generation and time.monotonic() < entry[1]:
                return entry[2]
            return None

    @contextmanager
    def ask(self, key: str) -> Iterator[Answer]:
        with self._guard:
            lock = self._asking.setdefault(key, threading.Lock())
        with lock:
            with self._guard:
                generation = self._generation
            answer = Answer(self._known(key))
            yield answer
            if answer.text is not None:
                with self._guard:
                    if generation == self._generation:
                        self._answers[key] = (
                            generation, time.monotonic() + self.seconds, answer.text,
                        )  # fmt: skip


@dataclass
class Answer:
    text: str | None
