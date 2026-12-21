#!/usr/bin/env python3
"""PYCOR-007 diagnostic: which Job constructions open a file. One fresh process, audit hook on `open`.

    python3 zone.py            SDK under test: $NCA_SDK_SRC, default sdk/python/src
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "shared"))
from endpoint import use_sdk  # noqa: E402

events = []
sys.addaudithook(lambda name, args: events.append(args[0]) if name == "open" else None)
nca = use_sdk()


def run(label, **kw):
    before = len(events)
    nca.Job("j", image="registry.example.com/a:1", **kw)
    print(f"{label}: {len(events) - before} open events {events[before:]}")


run("manual job")
run("schedule 0 3 * * *, default zone", schedule="0 3 * * *")
run("schedule */5 * * * *, Europe/Rome (first)", schedule="*/5 * * * *", timezone="Europe/Rome")
run("schedule */5 * * * *, Europe/Rome (again)", schedule="*/5 * * * *", timezone="Europe/Rome")
run("schedule */5 * * * *, Asia/Tokyo (new zone)", schedule="*/5 * * * *", timezone="Asia/Tokyo")
