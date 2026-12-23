#!/usr/bin/env python3
"""../check.py, unchanged, with the one repeat of EXPECTED.md: a request whose window held nothing
but `machine.idle` (the leader's own timer) is sent once more. Both observations are recorded.

  wrapper.py full|control      the same environment as check.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import check  # noqa: E402

send_row, attack = check.send_row, check.attack


def only_the_timer(entry):
    return not entry["unchanged"] and bool(entry["events"]) and set(entry["events"]) == {"machine.idle"}


def send_row_once_more(row, scope, via, phase, measure):
    entry = send_row(row, scope, via, phase, measure)
    if phase == 1 and measure and only_the_timer(entry) and entry["revision"][0] == entry["revision"][1]:
        check.say(f"REPEAT (harness): the window of {row.name} {scope} {via} held only machine.idle; sent once more")
        send_row(row, scope, via, phase, measure)
    return entry


def attack_once_more(rows, *args):
    attack(rows, *args)
    if only_the_timer(rows[-1]):
        check.say("REPEAT (harness): the window of this request of (3) held only machine.idle; sent once more")
        attack(rows, *args)


check.send_row, check.attack = send_row_once_more, attack_once_more
check.main(sys.argv[1])
