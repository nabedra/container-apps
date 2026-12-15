#!/usr/bin/env python3
"""COR-041 on a live cluster: declared command and env reach the container.

Runs in the client container (stdin): python3 - IMAGE_REF < check.py
Prints CHECK lines (verdicts and measured values) and RAW lines (the app logs as received).
"""
import hashlib
import json
import sys
import time
from uuid import uuid4

from nabedra_container_apps import App, Cluster
from nabedra_container_apps.errors import ContainerAppsError

IMAGE = sys.argv[1]
LIMIT = 131072  # MAX_ARG_STRLEN: "NAME=value" plus the terminating NUL
FAILS = []


def check(name, ok, **data):
    if not ok:
        FAILS.append(name)
    print("CHECK " + json.dumps({"check": name, "ok": bool(ok), **data}, ensure_ascii=True, sort_keys=True), flush=True)


def big_value(n):
    """Valid UTF-8 text of exactly n bytes: spaces, =, ", 2-, 3- and 4-byte characters, then ASCII padding."""
    unit = "ab =\"é日本\U0001F642 "
    out, size = [], 0
    while size + len(unit.encode()) <= n - 7:
        out.append(unit)
        size += len(unit.encode())
    s = "".join(out) + "0123456789abcdef" * ((n - size) // 16 + 1)
    s = s.encode()[:n].decode()
    assert len(s.encode()) == n
    return s


C = "a  b=c \"q\" éüß 日本語 \U0001F642 $HOME `x` \\n"
COMMAND = ["python3", "/p.py", "one arg with  spaces and $HOME", "a;b *", ""]
MAX_D = LIMIT - len("D=") - 1  # name D, "=", NUL


def read_logs(cluster, app_id, wait=45):
    deadline = time.monotonic() + wait
    while True:
        with cluster.apps.logs(app_id) as logs:
            lines = [(l.stream, l.message) for l in logs]
        if any(m == "DONE" for _, m in lines) or time.monotonic() > deadline:
            return lines
        time.sleep(1)


MARKERS = ("ARGV ", "ENVNAMES ", "ENVVAR ", "DONE")


def parse(lines):
    """The log splits a line longer than 65,536 bytes into several messages: a message that starts with no marker
    continues the one before it. The values are ASCII-escaped JSON, so a split never cuts a character."""
    joined, pieces = [], 0
    for stream, m in lines:
        if m.startswith(MARKERS) or not joined:
            joined.append(m)
        else:
            joined[-1] += m
            pieces += 1
    out = {"vars": {}, "continuation_messages": pieces}
    for m in joined:
        if m.startswith("ARGV "):
            out["argv"] = json.loads(m[5:])
        elif m.startswith("ENVNAMES "):
            out["names"] = json.loads(m[9:])
        elif m.startswith("ENVVAR "):
            parts = m.split(" ", 4)
            if parts[2] == "absent":
                out["vars"][parts[1]] = None
            else:
                out["vars"][parts[1]] = (int(parts[2]), parts[3], json.loads(parts[4]))
    return out


def deploy(cluster, app):
    d = cluster.deploy(app)
    try:
        d.wait_ready(timeout="90s")
        return "ready", None
    except ContainerAppsError as e:
        return "not_ready", f"{type(e).__name__}: {str(e)[:300]}"


def raw(app_id, lines):
    for stream, m in lines:
        print("RAW " + json.dumps({"app": app_id, "stream": stream, "message": m}, ensure_ascii=True), flush=True)


def spec(app_id, **kw):
    return App(app_id, image=IMAGE, port=None, reserved_cpu=0.1, reserved_memory="64Mi", max_memory="256Mi",
               stop_timeout="1s", **kw)


def main():
    tag = uuid4().hex[:6]
    with Cluster.from_env() as cluster:
        print("CHECK " + json.dumps({"check": "fixture", "image": IMAGE, "limit": LIMIT, "max_d_value_bytes": MAX_D,
                                     "command": COMMAND}, ensure_ascii=True), flush=True)
        # Largest value: D=<value> + NUL <= 131072 bytes.
        dval = big_value(MAX_D)
        app1 = spec(f"cor041-set-{tag}", command=COMMAND, env={"B": "pod", "C": C, "D": dval})
        state, err = deploy(cluster, app1)
        check("app1 ready", state == "ready", state=state, error=err)
        lines = read_logs(cluster, app1.id)
        raw(app1.id, lines)
        p = parse(lines)
        argv = p.get("argv") or []
        check("argv equals command exactly", argv == COMMAND, argv=argv)
        check("argv has no image entrypoint or cmd", "image-entry" not in argv and "image-cmd" not in argv)
        v = p["vars"]
        check("B is pod", bool(v.get("B")) and v["B"][2] == "pod", B=v.get("B") and v["B"][2])
        check("IMG is 1", bool(v.get("IMG")) and v["IMG"][2] == "1", IMG=v.get("IMG") and v["IMG"][2])
        check("C byte-equal", bool(v.get("C")) and v["C"][2].encode() == C.encode() and v["C"][0] == len(C.encode()),
              sent_bytes=len(C.encode()), got_bytes=v.get("C") and v["C"][0], sha256=hashlib.sha256(C.encode()).hexdigest())
        check("D byte-equal", bool(v.get("D")) and v["D"][2] is not None and v["D"][2].encode() == dval.encode()
              and v["D"][1] == hashlib.sha256(dval.encode()).hexdigest() and v["D"][0] == len(dval.encode()),
              sent_bytes=len(dval.encode()), got_bytes=v.get("D") and v["D"][0], sha256_sent=hashlib.sha256(dval.encode()).hexdigest(),
              sha256_got=v.get("D") and v["D"][1], log_messages=len(lines), continuation_messages=p["continuation_messages"])
        check("HOME is not substituted into argv", len(argv) > 2 and "$HOME" in argv[2], home=v.get("HOME") and v["HOME"][2])
        check("env names", True, names=p.get("names"))
        got = cluster.apps.get(app1.id)
        check("apps.get returns command and env", list(got.command) == COMMAND and dict(got.env) == {"B": "pod", "C": C, "D": dval})

        # Second app: command unset -> image entrypoint and cmd, image env.
        app2 = spec(f"cor041-default-{tag}")
        state, err = deploy(cluster, app2)
        check("app2 ready", state == "ready", state=state, error=err)
        lines = read_logs(cluster, app2.id)
        raw(app2.id, lines)
        p2 = parse(lines)
        check("command unset runs image entrypoint+cmd", p2.get("argv") == ["python3", "/p.py", "image-entry", "image-cmd"], argv=p2.get("argv"))
        v2 = p2["vars"]
        check("command unset: env is the image's", bool(v2.get("IMG")) and v2["IMG"][2] == "1" and bool(v2.get("B")) and v2["B"][2] == "image"
              and v2.get("C") is None and v2.get("D") is None, B=v2.get("B") and v2["B"][2], IMG=v2.get("IMG") and v2["IMG"][2])

        # Third app: command unset, env only (the override does not need a command).
        app3 = spec(f"cor041-envonly-{tag}", env={"B": "pod"})
        state, err = deploy(cluster, app3)
        lines = read_logs(cluster, app3.id)
        raw(app3.id, lines)
        p3 = parse(lines)
        check("command unset with env: image argv, B=pod, IMG=1",
              state == "ready" and p3.get("argv") == ["python3", "/p.py", "image-entry", "image-cmd"]
              and p3["vars"].get("B") is not None and p3["vars"]["B"][2] == "pod"
              and p3["vars"].get("IMG") is not None and p3["vars"]["IMG"][2] == "1", argv=p3.get("argv"))

        # Where the 128 KiB value stands: the daemon's answer for D of 131,070, 131,072 and 131,073 bytes.
        # Once through the SDK (which checks the entry locally) and once as a raw /v3/deploy body (the daemon's own answer).
        for n in (MAX_D + 1, 131072, 131073):
            val = big_value(n)
            probe_id = f"cor041-probe{n}-{tag}"
            try:
                spec(probe_id, command=COMMAND, env={"D": val})
                print("PROBE " + json.dumps({"via": "sdk", "d_value_bytes": n, "outcome": "constructed"}), flush=True)
            except ContainerAppsError as e:
                print("PROBE " + json.dumps({"via": "sdk", "d_value_bytes": n, "outcome": "refused", "class": type(e).__name__,
                                             "path": getattr(e, "path", None), "message": str(e)[:300]}, ensure_ascii=True), flush=True)
            body_spec = spec(probe_id, command=COMMAND, env={"D": "x"}).to_dict()
            body_spec["env"] = {"D": val}
            body = {"resources": [{"kind": "app", "spec": body_spec}], "refresh_images": False, "dry_run": False, "adopt": []}
            try:
                cluster._transport.request("POST", "/v3/deploy", body, write="repeatable", redact=[val])
                lines = read_logs(cluster, probe_id, wait=15)
                pr = parse(lines)
                print("PROBE " + json.dumps({"via": "api", "d_value_bytes": n, "outcome": "accepted",
                                             "got_bytes": pr["vars"].get("D") and pr["vars"]["D"][0], "log_messages": len(lines)}), flush=True)
                cluster.apps.remove(probe_id)
            except ContainerAppsError as e:
                print("PROBE " + json.dumps({"via": "api", "d_value_bytes": n, "outcome": "refused", "class": type(e).__name__,
                                             "path": getattr(e, "path", None), "request_id": getattr(e, "request_id", None),
                                             "status": getattr(e, "status", None), "message": str(e)[:300]}, ensure_ascii=True), flush=True)

        for a in (app1, app2, app3):
            cluster.apps.remove(a.id)
    print("RESULT " + ("FAIL " + ", ".join(FAILS) if FAILS else "all checks held"), flush=True)
    return 1 if FAILS else 0


sys.exit(main())
