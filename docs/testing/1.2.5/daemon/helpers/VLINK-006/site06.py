#!/usr/bin/env python3
"""VLINK-006: the shared test website (helpers/shared/website.py) with the one fault it lacks.

`late`: an answer that carries requests is made (`now` and `before` as usual) and sent `value` ms
later, as when it is held up on the way. `stall_ms` of the shared website waits before it reads its
clock, so it cannot show this. Nothing else differs; the shared file is not edited.

  VLINK006_SHARED=DIR site06.py STATE CERTS URL LISTEN CONTROL MODE
"""
import os
import sys

sys.path.insert(0, os.environ["VLINK006_SHARED"])
import website  # noqa: E402

website.ARMED["late"] = "an answer that carries requests is sent `value` ms after it was made"


class Site06(website.Site):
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
