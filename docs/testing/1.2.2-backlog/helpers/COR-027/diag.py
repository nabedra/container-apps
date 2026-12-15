"""Diagnose a mismatch between a CLI answer and the direct API answer (names of differing fields only)."""
import json, sys
import ctxlib as c

def walk(a, b, path=""):
    if isinstance(a, dict) and isinstance(b, dict):
        for k in sorted(set(a) | set(b)):
            if k not in a: yield f"{path}/{k}: only in direct"
            elif k not in b: yield f"{path}/{k}: only in cli"
            else: yield from walk(a[k], b[k], f"{path}/{k}")
    elif isinstance(a, list) and isinstance(b, list) and len(a) == len(b):
        for i, (x, y) in enumerate(zip(a, b)): yield from walk(x, y, f"{path}[{i}]")
    elif a != b:
        yield f"{path}: direct {json.dumps(a)[:70]} cli {json.dumps(b)[:70]}"

c.nca("alice", "context", "use", "a")
for args, path in ((["machines"], "/v3/machines"), (["machine", "get", "0000000000000001"], "/v3/machines/0000000000000001"),
                   (["app", "get", "web-b"], "/v3/apps/web-b"), (["webhook", "list"], "/v3/webhooks"),
                   (["machine-scale", "get"], "/v3/machine-scale"), (["prices", "get"], "/v3/prices"), (["events", "--limit", "5"], "/v3/events?limit=5")):
    st, d = c.api("m1", c.read_key("key1"), "GET", path)
    rc, out, err = c.nca("alice", "--json", *args)
    try: cli = json.loads(out if rc == 0 else err)
    except ValueError: cli = out or err
    print("nca", " ".join(args), "direct", st, "cli rc", rc)
    for line in list(walk(d, cli))[:6]: print("    ", line)
