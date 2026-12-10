"""A virtual clock for the SDK's own waits (``wait_ready``, ``runs.wait``, ``drain``).

The waits poll once a second (``drain``: every 2 s) up to a deadline of minutes; a test that wants to
look at five minutes of polling must not take five minutes. ``virtual_time()`` replaces the ``time``
module that ``_common``, ``_deployment``, ``_crons`` and ``_machines`` use with a clock whose
``sleep`` only moves its own hands. The transport (connections, deadlines, retry backoff) keeps the
real clock, so what is measured is the SDK's decision to ask again and to give up, not the network.
"""

from __future__ import annotations

import contextlib
from typing import Iterator
from unittest import mock

__all__ = ["VirtualClock", "virtual_time"]


class VirtualClock:
    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def time(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += max(0.0, seconds)

    @property
    def elapsed(self) -> float:
        return self.now - 1000.0


@contextlib.contextmanager
def virtual_time() -> Iterator[VirtualClock]:
    from nabedra_container_apps import _common, _crons, _deployment, _machines

    clock = VirtualClock()
    with contextlib.ExitStack() as stack:
        for module in (_common, _crons, _deployment, _machines):
            stack.enter_context(mock.patch.object(module, "time", clock))
        yield clock
