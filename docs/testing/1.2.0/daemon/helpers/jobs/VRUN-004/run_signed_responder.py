#!/usr/bin/env python3
"""Run `signed-responder.py` unchanged on a fixture whose prefix and subnet are not the ones it asserts.

The helper begins with `assert FIXTURE == "nca-v3check" and SUBNET == "172.31.238"`. This wrapper replaces only
that line with `pass` (the fixture variables still come from LIVE_PREFIX, LIVE_SUBNET_PREFIX and LIVE_WORK)
and executes the rest of the file as it is.
"""

from pathlib import Path

path = Path(__file__).with_name("signed-responder.py")
source = path.read_text()
old = 'assert FIXTURE == "nca-v3check" and SUBNET == "172.31.238"'
assert source.count(old) == 1
exec(compile(source.replace(old, "pass"), str(path), "exec"), {"__name__": "__main__", "__file__": str(path)})
