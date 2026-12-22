#!/usr/bin/env python3
"""VLINK-006: the shared test website (helpers/shared/website.py) with the two things it lacks.

`late`: an answer that carries requests is made (`now` and `before` as usual) and sent `value` ms
later, as when it is held up on the way. `stall_ms` of the shared website waits before it reads its
clock, so it cannot show this.

The gate: after `gate_close`, a call that was read is not handled until `gate_open`. `gate_open` closes
without an answer every waiting call that arrived before `drop_before` (the calls of a leader that was
stopped meanwhile). With it, a request queued while a new leader's first call waits goes in the answer
to that call.

Nothing else differs; the shared file is not edited.

  VLINK006_SHARED=DIR site06.py STATE CERTS URL LISTEN CONTROL MODE
"""
import os
import sys
import threading
import time

sys.path.insert(0, os.environ["VLINK006_SHARED"])
import website  # noqa: E402

website.ARMED["late"] = "an answer that carries requests is sent `value` ms after it was made"


website.OPS.update({"gate_close", "gate_waiting", "gate_open"})


class Site06(website.Site):
    def __init__(self, *args):
        super().__init__(*args)
        self.gate = threading.Event()
        self.gate.set()
        self.waiting = {}           # seq -> mono_ms of arrival, of the calls at the gate
        self.drop_before = 0

    def gate_close(self):
        self.gate.clear()

    def gate_waiting(self):
        with self.cv:
            return list(self.waiting.values())

    def gate_open(self, drop_before):
        self.drop_before = drop_before
        self.gate.set()

    def _take_armed(self, label, kinds, call):
        # {"status"} is the first thing the shared website does with a call it has read.
        if kinds == {"status"} and not self.gate.is_set():
            self._at_gate(call)
        return super()._take_armed(label, kinds, call)

    def _at_gate(self, call):
        with self.cv:
            self.waiting[call["seq"]] = call["mono_ms"]
        began = time.monotonic()
        while not self.gate.wait(0.01):
            if self.listener is None:
                raise website.Fault()
        with self.cv:
            del self.waiting[call["seq"]]
        call["gate_ms"] = round((time.monotonic() - began) * 1000, 1)
        if call["mono_ms"] < self.drop_before:
            call["fault"].append("gate_dropped")
            raise website.Fault()

    def _reply(self, conn, call, status, payload, sent=None, half=False):
        if status == 200 and sent and sent.get("requests"):
            _, value, _ = self._take_armed(call.get("link"), {"late"}, call)
            if value is not None:
                call["late_ms"] = int(value)
                self._sleep(int(value), conn, call)
                call["released_t"] = website.now_ms()
        return super()._reply(conn, call, status, payload, sent, half)


def main(argv):
    state, certs, url, listen, control, mode = argv
    site = Site06(state, certs, url, listen, mode, "acme-prod")
    site.start()
    website.serve_control(site, control)


if __name__ == "__main__":
    main(sys.argv[1:])
