#!/usr/bin/env python3
"""COR-107: five controllers on a fleet of five idle machines (``fleet.sh up`` with FLEET_SIZE=5).

m1 inits (it serves ingress), m2 joins as a controller with ``--ingress``, m3, m4 and m5 join as controllers. Three of
them become voters and two stand by. The admin key is written to ``$LIVE_WORK/api_key`` (mode 0600) and never printed.
The machines also get a test CA for the webhook receiver that ``check.py`` runs in the client container.
"""
import os
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "shared"))
import restore_lib as R  # noqa: E402

MACHINES = ["m1", "m2", "m3", "m4", "m5"]


def say(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def role(m):
    rc, body = R.nca(m, "status")
    return body["local"].get("role") if isinstance(body, dict) and "local" in body else str(body)[:80]


def receiver_pki():
    """A test CA and a certificate for the client container's address, trusted by the five machines."""
    pki = Path(R.WORK) / "pki"
    pki.mkdir(parents=True, exist_ok=True)
    os.chmod(pki, 0o700)
    if not (pki / "srv.crt").exists():
        subprocess.run(["bash", "-ec", f"""cd {pki}
openssl req -x509 -newkey rsa:2048 -nodes -keyout ca.key -out ca.crt -days 2 -subj /CN=cor107-test-ca \
  -addext basicConstraints=critical,CA:TRUE -addext keyUsage=critical,keyCertSign,cRLSign >/dev/null 2>&1
printf 'subjectAltName=IP:{R.SUBNET}.30\\nextendedKeyUsage=serverAuth\\nbasicConstraints=CA:FALSE\\n' >ext
openssl req -newkey rsa:2048 -nodes -keyout srv.key -out srv.csr -subj /CN=cor107-receiver >/dev/null 2>&1
openssl x509 -req -in srv.csr -CA ca.crt -CAkey ca.key -CAcreateserial -out srv.crt -days 2 -extfile ext >/dev/null 2>&1
"""], check=True)
    for m in MACHINES:
        R.run(["docker", "cp", str(pki / "ca.crt"), f"{R.ctr(m)}:/usr/local/share/ca-certificates/cor107-test-ca.crt"])
        rc, _, err = R.mx(m, "update-ca-certificates")
        say(f"test CA on {m}: rc {rc}")
        if rc:
            sys.exit(5)


def main():
    key = R.init_cluster("m1", R.P)
    fd = os.open(os.path.join(R.WORK, "api_key"), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.write(fd, key.encode())
    os.close(fd)
    say("init on m1 done")
    for m in MACHINES[1:]:
        peer = "m1" if m == "m2" else "m2"
        rc, body, took = R.join(m, peer, role="controller", ingress=(m == "m2"))
        say(f"join {m} rc {rc} {took:.1f} s", "" if rc == 0 else str(body)[:200])
        if rc:
            sys.exit(2)
    api = R.Api(R.ip("m1"), key)

    def settled():
        st = api.get("/v3/cluster/status")
        ms = api.items("/v3/machines")
        roles = {m: role(m) for m in MACHINES}
        ok = (len(ms) == 5 and all(x["state"] == "active" for x in ms)
              and sorted(roles.values()) == ["standby", "standby", "voter", "voter", "voter"])
        return {"status": st, "roles": roles} if ok else None

    s = R.wait_until("3 voters and 2 standbys", settled, 300, every=3, log=say)
    if not s:
        say("NOT SETTLED", {m: role(m) for m in MACHINES})
        sys.exit(3)
    say("roles", s["roles"], "leader", s["status"].get("leader_id"), "voters", s["status"].get("voter_ids"))
    receiver_pki()
    say("enrolled; load", R.load())


if __name__ == "__main__":
    main()
