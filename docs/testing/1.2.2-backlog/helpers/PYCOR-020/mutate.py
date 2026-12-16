#!/usr/bin/env python3
"""PYCOR-020 negative control: patch a COPY of the SDK so that a watch also yields events at or before
its cursor. Usage: mutate.py <package dir of the copy>/events.py   (the copy was made with cp -rL).

Three changes in `Watch` (events.py):
  1. the cursor sent on every open is 3 lower than the one the watch holds;
  2. a watch without a cursor reopens its stream 3 below the head the server names;
  3. the line that drops an event whose id is not above the last yielded one is removed.
"""

import sys

path = sys.argv[1]
text = open(path, encoding="utf-8").read()

patches = [
    ('            query.append(("cursor", self._last))\n',
     '            query.append(("cursor", max(0, self._last - 3)))\n'),
    ('                self._last = int(header.strip())\n                self._resume_known = True\n',
     '                self._last = int(header.strip())\n                self._resume_known = True\n'
     '                stream.close()\n'
     '                query = [q for q in query if q[0] != "cursor"] + [("cursor", max(0, self._last - 3))]\n'
     '                stream = self._transport.stream("/v3/events", query=query, retry=retry, budget=budget)\n'),
    ('                if self._last is not None and event_or_error.id <= self._last:\n'
     '                    continue  # already yielded before a reconnect\n',
     '                pass\n'),
]
for old, new in patches:
    assert text.count(old) == 1, f"patch point not found exactly once: {old!r}"
    text = text.replace(old, new)
open(path, "w", encoding="utf-8").write(text)
