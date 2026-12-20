#!/usr/bin/env python3
"""Negative control of PYCOR-001: patch a COPY of the SDK so that ``Cluster.status()`` reads the leader and connects to it.
python3 mutate.py DIR/nabedra_container_apps

``status()`` takes ``leader_id`` from the answer, finds that machine's address in ``machines.list()`` and points the
transport at it (``Transport._retarget`` closes the idle connections and changes the endpoint). Every later call of the
client then goes to the leader, whatever controller the client was built from.
"""
import sys
from pathlib import Path

root = Path(sys.argv[1])


def patch(name: str, old: str, new: str) -> None:
    path = root / name
    text = path.read_text(encoding="utf-8")
    assert text.count(old) == 1, (name, text.count(old))
    path.write_text(text.replace(old, new), encoding="utf-8")
    print("patched", path)


patch("cluster.py",
      '        return ClusterStatus._from_wire(self._transport.request("GET", "/v3/cluster/status"))\n',
      '        status = ClusterStatus._from_wire(self._transport.request("GET", "/v3/cluster/status"))\n'
      '        if status.leader_id is not None:  # CONTROL: read the leader from status() and connect to it\n'
      '            for machine in self.machines.list():\n'
      '                if machine.id == status.leader_id:\n'
      '                    self._transport._retarget(machine.address)\n'
      '        return status\n')
patch("_transport.py",
      '    # ── properties ──────────────────────────────────────────────────────────────────────────\n    @property\n    def endpoint(self) -> str:\n',
      '    def _retarget(self, address: str) -> None:  # CONTROL\n'
      '        endpoint = parse_endpoint(address)\n'
      '        with self._lock:\n'
      '            idle, self._idle = self._idle, []\n'
      '            self._endpoint = endpoint\n'
      '        for conn in idle:\n'
      '            conn.close()\n\n'
      '    # ── properties ──────────────────────────────────────────────────────────────────────────\n    @property\n    def endpoint(self) -> str:\n')
