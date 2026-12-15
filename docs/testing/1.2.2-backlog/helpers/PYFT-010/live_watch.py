#!/usr/bin/env python3
"""PYFT-010, extra observation (not a criterion): the SDK against the real daemon of the throwaway
cluster. A watch from cursors 0 and 1 (both below the retained floor) must raise CursorExpiredError
on its first next(). Run: live client m2 python3 - < live_watch.py"""

import time

from nabedra_container_apps import Cluster
from nabedra_container_apps.errors import CursorExpiredError, NotFoundError

with Cluster.from_env() as cluster:
    for cursor in (0, 1):
        start = time.monotonic()
        watch = cluster.watch(cursor=cursor)
        try:
            next(watch)
            print(f"cursor {cursor}: yielded an event")
        except CursorExpiredError as error:
            print(f"cursor {cursor}: CursorExpiredError status={error.status} code={error.code} "
                  f"not_found_error={isinstance(error, NotFoundError)} after {time.monotonic() - start:.3f} s: {error}")
