"""PYEDGE-007 on a live cluster (admin API v3), run in the client container with the SDK of the clone.

    cat corpus.py live_check.py | live client m2 python3 - IMAGE_REF MODE        # MODE: deploy | refuse

(corpus.py is concatenated in front: the client container has only the SDK.) Prints CHECK lines with measured values.

deploy  App edge007-all: every value of the corpus in an env entry (V01..), as a command item (after python3 /p.py) and, where the
        API accepts it, as a label value; the process reads its own /proc/self/environ and /proc/self/cmdline (image/p.py) and
        apps.get returns the declaration. App edge007-boundary: two env entries of exactly 131,072 bytes (name, "=", multibyte
        value, NUL), one with a one-letter name and one with a 14-letter name. Both apps are left running for procread.py.
refuse  The same boundary app updated with one more encoded byte in one entry (and then in the other): ValidationError with the
        path and a request id, and the cluster revision, the app version and the stored env are unchanged. Removes both apps.
"""
import hashlib
import json
import sys
import time

from nabedra_container_apps import App, Cluster
from nabedra_container_apps.errors import ContainerAppsError, ValidationError

IMAGE, MODE = sys.argv[1], sys.argv[2]
ALL, BOUNDARY = "edge007-all", "edge007-boundary"
SHORT_NAME, LONG_NAME = "E", "NAMEDLONGENTRY"
FAILS = []


def check(name, ok, **data):
    if not ok:
        FAILS.append(name)
    print("CHECK " + json.dumps({"check": name, "ok": bool(ok), **data}, ensure_ascii=True, sort_keys=True), flush=True)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def spec(app_id, **kw):
    return App(app_id, image=IMAGE, port=None, reserved_cpu=0.1, reserved_memory="64Mi", max_memory="256Mi",
               stop_timeout="1s", **kw)


def deploy_and_wait(cluster, app):
    d = cluster.deploy(app)
    try:
        d.wait_ready(timeout="120s")
        return "ready", None
    except ContainerAppsError as e:
        return "not_ready", f"{type(e).__name__}: {str(e)[:300]}"


def read_logs(cluster, app_id, wait=60):
    deadline = time.monotonic() + wait
    while True:
        with cluster.apps.logs(app_id) as logs:
            lines = [(l.stream, l.message) for l in logs]
        if any(m == "DONE" for _, m in lines) or time.monotonic() > deadline:
            return lines
        time.sleep(1)


def parse(lines):
    out = {"env": {}, "argv": None}
    for _, m in lines:
        if m.startswith("ARGV "):
            out["argv"] = json.loads(m[5:])
        elif m.startswith("ENV "):
            _, name, size, digest, shown = m.split(" ", 4)
            out["env"][name] = (int(size), digest, None if shown == "-" else json.loads(shown))
    return out


def parse_big(line):
    """BIG <name> <bytes> <sha256> <json: first 40 bytes> <json: last 40 bytes>."""
    _, _, rest = line.partition(" ")
    name, size, digest, tail = rest.split(" ", 3)
    decoder = json.JSONDecoder()
    first_json, end = decoder.raw_decode(tail)
    last_json, _ = decoder.raw_decode(tail[end:].lstrip())
    return name, int(size), digest, first_json, last_json


def values():
    return [text for _, text, _ in VALUES]


def env_labels_command():
    env = {env_name(i): t for i, (_, t, _) in enumerate(VALUES, 1)}
    labels = {label_key(i): t for i, (_, t, _) in enumerate(VALUES, 1) if label_ok(t)}
    command = ["python3", "/p.py"] + values()
    return env, labels, command


def boundary_app(extra_short=0, extra_long=0):
    return spec(BOUNDARY, command=["python3", "/p.py"], env={
        SHORT_NAME: value_for_entry(SHORT_NAME, LIMIT + extra_short),
        LONG_NAME: value_for_entry(LONG_NAME, LIMIT + extra_long)})


def do_deploy(cluster):
    r0 = cluster.status().revision
    env, labels, command = env_labels_command()
    check("fixture", True, image=IMAGE, values=len(VALUES), label_values=len(labels), command_items=len(command) - 2,
          revision_before=r0)
    app = spec(ALL, command=command, env=env, labels=labels)
    state, err = deploy_and_wait(cluster, app)
    check("edge007-all ready", state == "ready", state=state, error=err)
    got = cluster.apps.get(ALL)
    bad_env = [k for k, t in env.items() if got.env.get(k) is None or got.env[k].encode() != t.encode()]
    bad_labels = [k for k, t in labels.items() if got.labels.get(k) is None or got.labels[k].encode() != t.encode()]
    bad_cmd = [i for i, t in enumerate(command) if i >= len(got.command) or got.command[i].encode() != t.encode()]
    check("apps.get returns env byte for byte", not bad_env and len(got.env) == len(env), env_values=len(env), differ=bad_env)
    check("apps.get returns labels byte for byte", not bad_labels and len(got.labels) == len(labels), label_values=len(labels), differ=bad_labels)
    check("apps.get returns command byte for byte", not bad_cmd and len(got.command) == len(command), command_items=len(command), differ=bad_cmd)
    lines = read_logs(cluster, ALL)
    for stream, m in lines:
        print("RAW " + json.dumps({"app": ALL, "stream": stream, "message": m}, ensure_ascii=True), flush=True)
    p = parse([(s, m) for s, m in lines if not m.startswith("BIG ")])
    check("process argv equals the command items", p["argv"] is not None and [a.encode("utf-8", "surrogateescape") for a in p["argv"]] ==
          [t.encode() for t in values()], items=len(p["argv"] or []))
    wrong = []
    for k, t in env.items():
        e = p["env"].get(k)
        if e is None or e[0] != len(t.encode()) or e[1] != sha(t.encode()) or e[2] is None or e[2].encode("utf-8", "surrogateescape") != t.encode():
            wrong.append(k)
    check("process environment equals the env values", not wrong and len(p["env"]) == len(env), env_values=len(p["env"]), differ=wrong)

    state, err = deploy_and_wait(cluster, boundary_app())
    check("edge007-boundary ready (two entries of exactly 131,072 bytes)", state == "ready", state=state, error=err)
    short = value_for_entry(SHORT_NAME, LIMIT)
    long = value_for_entry(LONG_NAME, LIMIT)
    got = cluster.apps.get(BOUNDARY)
    check("apps.get returns both boundary entries byte for byte", got.env.get(SHORT_NAME) is not None and got.env[SHORT_NAME].encode() == short.encode()
          and got.env.get(LONG_NAME) is not None and got.env[LONG_NAME].encode() == long.encode(),
          short_name_value_bytes=len(got.env[SHORT_NAME].encode()), long_name_value_bytes=len(got.env[LONG_NAME].encode()),
          entry_bytes=[entry_bytes(SHORT_NAME, got.env[SHORT_NAME]), entry_bytes(LONG_NAME, got.env[LONG_NAME])])
    lines = read_logs(cluster, BOUNDARY)
    for stream, m in lines:
        print("RAW " + json.dumps({"app": BOUNDARY, "stream": stream, "message": m[:300]}, ensure_ascii=True), flush=True)
    big = {}
    for _, m in lines:
        if m.startswith("BIG "):
            name, size, digest, first, last = parse_big(m)
            big[name] = (size, digest, first, last)
    for name, text in ((SHORT_NAME, short), (LONG_NAME, long)):
        raw = text.encode()
        e = big.get(name)
        check(f"process environment entry {name} is the sent value", e is not None and e[0] == len(raw) and e[1] == sha(raw)
              and e[2].encode("utf-8", "surrogateescape") == raw[:40] and e[3].encode("utf-8", "surrogateescape") == raw[-40:],
              value_bytes=e and e[0], entry_bytes_in_process=e and len(name.encode()) + 1 + e[0] + 1, sha256_sent=sha(raw),
              sha256_process=e and e[1], characters=len(text))
    check("revision after the deploys", True, revision=cluster.status().revision)
    print("HOLD apps running for procread.py", flush=True)


def do_refuse(cluster):
    before_rev = cluster.status().revision
    before = cluster.apps.get(BOUNDARY)
    before_env = {k: v for k, v in before.env.items()}
    check("state before", True, revision=before_rev, version=before.version, entries={k: len(v.encode()) for k, v in before_env.items()})
    for label, extra_short, extra_long in (("one more byte in the one-letter entry", 1, 0), ("one more byte in the 14-letter entry", 0, 1)):
        exc = None
        try:
            cluster.deploy(boundary_app(extra_short, extra_long))
        except ContainerAppsError as e:
            exc = e
        name = SHORT_NAME if extra_short else LONG_NAME
        size = LIMIT + 1
        check(f"refused: {label}", type(exc) is ValidationError and exc.code == "invalid" and exc.status == 400 and exc.path == f'resources[0].env["{name}"]'
              and bool(exc.request_id) and exc.request_id.startswith("req_"),
              exception=type(exc).__name__ if exc else None, path=getattr(exc, "path", None), request_id=getattr(exc, "request_id", None),
              status=getattr(exc, "status", None), entry_bytes=size, message=str(exc)[:200] if exc else None)
        after = cluster.apps.get(BOUNDARY)
        same = {k: v for k, v in after.env.items()} == before_env and all(after.env[k].encode() == before_env[k].encode() for k in before_env)
        check(f"unchanged after: {label}", cluster.status().revision == before_rev and after.version == before.version and same,
              revision=cluster.status().revision, version=after.version, env_equal=same)
    for app_id in (ALL, BOUNDARY):
        cluster.apps.remove(app_id)
    print("removed both apps", flush=True)


def main():
    with Cluster.from_env() as cluster:
        {"deploy": do_deploy, "refuse": do_refuse}[MODE](cluster)
    print("RESULT " + ("FAIL " + ", ".join(FAILS) if FAILS else "all checks held"), flush=True)
    return 1 if FAILS else 0


sys.exit(main())
