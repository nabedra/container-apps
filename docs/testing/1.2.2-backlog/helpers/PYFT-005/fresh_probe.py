#!/usr/bin/env python3
"""PYFT-005, extra observation (not a criterion): is the "resend once at no cost" of a kept-alive connection
that turns out dead (``_AttemptFailed.fresh``, sdk/python/src/nabedra_container_apps/_transport.py) ever true?

One call on a pooled, live connection whose server closes without an answer (the first receipt of a write is
read and dropped with FIN). The SDK's ``_attempt`` is wrapped to print what each failure carries. No product
file is changed. Usage: python3 fresh_probe.py"""

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import check  # noqa: E402

nca = check.nca
Transport = nca._transport.Transport
original = Transport._attempt


def wrapped(self, *args, **kwargs):
    start = time.monotonic()
    try:
        return original(self, *args, **kwargs)
    except BaseException as exc:  # noqa: BLE001
        print(f"attempt failed after {time.monotonic() - start:.3f} s: sent={getattr(exc, 'sent', None)} "
              f"fresh={getattr(exc, 'fresh', None)} ({getattr(exc, 'detail', exc)})")
        raise


Transport._attempt = wrapped
with check.Ep("keepalive", "fin") as ep:
    cluster = nca.Cluster(ep.url, api_key=ep.api_key)
    cluster.status()
    idle = list(cluster._transport._idle)
    print(f"pool before the write: {len(idle)} connection, bytes it has received so far: {idle[0].received}, dead: {idle[0].stale()}")
    start = time.monotonic()
    cluster.apps.set_max_runtime("app-0", "1s")
    print(f"the write returned after {time.monotonic() - start:.3f} s; requests of the write: "
          f"{[(q.method, q.conn, (q.header('idempotency-key') or '')[:8]) for q in ep.log if q.method == 'POST']}")
