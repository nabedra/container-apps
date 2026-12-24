"""Runs the 1.2.2 check.py. On a product with `nca ingress` units (1.2.6) nothing listens on 127.0.0.1:2019
and no proxy configuration can be read over HTTP, so, as a CANDIDATE READING for the orchestrator to fix:
a listener of the check's own is put on 127.0.0.1:2019 of every machine (the loopback service the pods
must not reach, and the target of the control's NAT rule), and the hash of the route configuration is that
of the ingress's table.json. On 1.2.5 nothing is changed."""
import os
import sys

script = os.path.abspath(sys.argv[1])
sys.path.insert(0, os.path.dirname(script))
sys.argv = [script, *sys.argv[2:]]
import check  # noqa: E402

_, units = check.sh("m1", "systemctl list-unit-files --no-legend 'nca-ingress*' | head -1")
if units.strip():
    print("NOTE 1.2.6 reading: the check's own listener on 127.0.0.1:2019, the hash of table.json", flush=True)
    for machine in check.MACHINES:
        check.sh(machine, "systemctl is-active --quiet sec014-listener || systemd-run --collect --unit sec014-listener "
                          "systemd-socket-activate --accept --inetd -l 127.0.0.1:2019 /bin/sh -c "
                          "'printf \"HTTP/1.1 200 OK\\r\\nContent-Length: 0\\r\\n\\r\\n\"; sleep 1'")

    def config_hash(machine):
        _, out = check.sh(machine, "cat /var/lib/nca-ingress/table.json | sha256sum")
        return out.split()[0] if out.split() else None

    check.config_hash = config_hash
check.main()
