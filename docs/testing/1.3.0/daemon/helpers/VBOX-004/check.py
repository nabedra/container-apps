"""VBOX-004 functional scope. No benchmark or retry."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import sys
import time
import traceback

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent / "VBOX-023"), str(HERE.parents[5] / "sdk/python/src")]
from fixture import controller
from nabedra_container_apps import Cluster

CLIENT = """
import json
from pathlib import Path
from urllib.request import urlopen
def get(path):
    with urlopen('http://127.0.0.1:17004/' + path, timeout=5) as reply:
        return json.load(reply)
"""
IDENTITY = CLIENT + """
kernel, control = get("sample")
import base64, hashlib, re, socket, subprocess
alg, public, *_ = Path("/run/nca/ssh_host_ed25519_key.pub").read_text().split()
assert alg == 'ssh-ed25519'
ssh = hashlib.sha256(base64.b64decode(public, validate=True)).hexdigest()
mid = Path("/etc/machine-id").read_text().strip()
assert re.fullmatch("[0-9a-f]{32}", mid)
links = json.loads(subprocess.check_output(["ip", "-j", "-4", "addr", "show", "dev", "eth0"]))
addr, = [a["local"] for a in links[0]["addr_info"] if a["scope"] == "global"]
print(json.dumps(dict(kernel=kernel, control=control, ssh=ssh, machine=mid,
                      hostname=socket.gethostname(), address=addr)))
"""
STATE = CLIENT + """
print(json.dumps([Path("/marker").read_text(), *get("state")]))
"""


def run(box, code, *, mode=None):
    command = "python3 -" if mode is None else "node --input-type=module - " + mode
    reply = box.run(f"{command} <<'END'\n{code}\nEND", timeout="65s")
    if reply.exit_code:
        print(box.name, "command exit", reply.exit_code, mode or "python")
    assert reply.exit_code == 0
    return json.loads(reply.stdout)


def page(box, mode):
    return run(box, (HERE / "page.mjs").read_text(), mode=mode)


def unique(samples):
    return all(samples) and len(samples) == len(set(samples))


def compare(all_ids):
    for field in all_ids[0]:
        samples = [row[field] for row in all_ids]
        print(field, "distinct", len(set(samples)), "of", len(samples),
              "accepted", unique(samples))
    assert len(all_ids) == 6
    control = [row["control"] for row in all_ids]
    assert all(control) and len(set(control)) == 1 and not unique(control)
    return all(unique([row[k] for row in all_ids]) for k in all_ids[0] if k != "control")


def check(boxes):
    with ExitStack() as stack:
        source = stack.enter_context(boxes.create("source", cpu=1, memory="2Gi", disk="8Gi",
                                                  sleep_after=None))
        server = (HERE / "server.py").read_text()
        job = source.start(f"exec python3 -u - <<'END'\n{server}\nEND")
        deadline = time.monotonic() + 30
        while job.logs() != "ready\n":
            assert time.monotonic() < deadline
            time.sleep(.2)
        original = run(source, STATE)
        assert original[0] == "origin" and len(original[1]) == 64 and original[2] == 41
        original_page = page(source, "fill")
        assert original_page[1:4] == ["Fork", "http://127.0.0.1:17004/", ""]
        assert original_page[0] and len(original_page[4]) == 36
        print("source live, marker origin, server counter 41, unsaved field length 36")

        live = [source]
        for i in range(1, 6):
            copy = stack.enter_context(source.fork("copy-" + str(i)))
            live.append(copy)
            print("fork", i, copy.state)
        assert len({b.id for b in live}) == 6

        # No earlier client requests to a copy. The same validator sees
        # kernel samples and the separate unreseeded control stream.
        passed = compare([run(box, IDENTITY) for box in live])
        for box in live:
            marker, instance, count = run(box, STATE)
            same = page(box, "read") == original_page
            print(box.name, "page with draft", same, "marker", marker == original[0],
                  "service", instance == original[1], "counter", count)
            passed &= same and [marker, instance, count] == original

        for i, box in enumerate(live, start=1):
            count = run(box, CLIENT + f"""
Path("/marker").write_text("disk-{i}")
print(get("add/{i}"))
""")
            passed &= count == 41 + i
        for stage in ("before", "after"):
            if stage == "after":
                removed = live.pop()
                removed.remove()
                remaining = {b.id for b in boxes.list()}
                print("after removal, remaining", len(remaining), "removed absent",
                      removed.id not in remaining)
                passed &= remaining == {b.id for b in live}
            for i, box in enumerate(live, start=1):
                marker, instance, count = run(box, STATE)
                print(stage, box.name, "own marker", marker == f"disk-{i}",
                      "service", instance == original[1], "counter", count)
                passed &= [marker, instance, count] == [f"disk-{i}", original[1], 41 + i]
        assert passed


def main():
    while os.getloadavg()[0] >= 8:
        time.sleep(2)
    print("load", os.getloadavg()[0], "cpus", os.cpu_count())
    with controller() as key, Cluster("10.90.23.1:7400", api_key=key, timeout="120s") as client:
        check(client.sandboxes)
    print("VBOX-004 functional checks complete, performance excluded")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        frames = traceback.extract_tb(exc.__traceback__)
        reason = next((s for s in ("sandbox network unavailable", "sandbox did not start",
                                   "not enough room", "sandbox assignment ended", "fork source",
                                   "cannot restore programs", "waiting for space")
                       if s in getattr(exc, "message", "")), "other")
        print(type(exc).__name__, getattr(exc, "status", None), reason,
              [(Path(f.filename).name, f.lineno) for f in frames[-6:]])
        sys.exit(1)
