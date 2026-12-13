#!/usr/bin/env python3
"""Run the earlier VDEP-006 diagnostics helper unchanged on the candidate fixture (nca-p006).

The earlier helper (diagnostics.py) pins its fixture name and subnet to nca-v3check. This wrapper
imports it and replaces only that fixture check, so its scenario, scanner and controls run as
written on the candidate.
"""

import sys

import diagnostics
from v3_fixture import FIXTURE, SUBNET, VOTERS, Http, emit, local


def fixture(sha):
    assert (FIXTURE, SUBNET) == ('nca-p006', '172.31.203')
    for machine in diagnostics.MACHINES:
        assert local(machine, 'sha256sum', '/usr/local/bin/nca').stdout.split()[0].decode() == sha
    states = [Http(machine).ok('GET', 'cluster/status') for machine in VOTERS]
    assert len({state['id'] for state in states}) == 1
    for state in states:
        assert state['name'] == FIXTURE and state['quorum_available'] and state['machine_count'] == 4
        assert sorted(map(int, state['voter_ids'])) == [1, 2, 4]
    emit('fixture', fixture=FIXTURE, sha256=sha, controllers=3, workers=1)


diagnostics.fixture = fixture

if __name__ == '__main__':
    sys.exit(diagnostics.main(sys.argv[1]))
