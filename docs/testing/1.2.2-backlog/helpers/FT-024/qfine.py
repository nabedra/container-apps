#!/usr/bin/env python3
"""FT-024 fine probe, run with `docker exec` inside the client pod around the restart of the daemon: the same query and
the same resolver as qloop.py, but every STEP seconds, to time the moment the resolver serves again to better than the
1 s of the main loop. It is a supplement; the criteria are judged on qloop.py's log.

    qfine.py DURATION STEP NAME [NAME ...]
"""
import sys
import threading
import time

sys.path.insert(0, "/opt/t")
import qloop  # noqa: E402


def main():
    duration, step, names = float(sys.argv[1]), float(sys.argv[2]), sys.argv[3:]
    server, lines = qloop.resolver()
    print('{"hdr":true,"fine":true,"resolv_conf":%s,"t":%.3f}' % (str(lines).replace("'", '"'), time.time()), flush=True)
    end = time.time() + duration
    nxt = time.time()
    qid = 20000
    while time.time() < end:
        for name in names:
            qid = qid % 65535 + 1
            threading.Thread(target=qloop.ask, args=(server, name, qid), daemon=True).start()
        nxt += step
        time.sleep(max(0.0, nxt - time.time()))
    time.sleep(qloop.TIMEOUT + 1)


if __name__ == "__main__":
    main()
