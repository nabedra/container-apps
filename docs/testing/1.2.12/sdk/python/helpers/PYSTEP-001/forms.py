"""PYSTEP-001 (1), (2) and the negative control: what an installed SDK does with the four forms of the plan.

    VENV/bin/python forms.py        one line of JSON for each thing it did, with "ok"

check.py runs it with the SDK of 1.2.12, where every line has to be ok, and with the one of 1.2.11, where every line
with a rollout has to fail and the one without a rollout has to be as before. It asks no cluster.
"""
import json

import nabedra_container_apps as nca

TEN = 600_000  # ms
WEB = {"image": "ghcr.io/me/web:latest", "routes": ["web.example.com"], "scale": 4}

# What the plan's table has, what it is on the wire, and the same written out.
FORMS = {
    'Rollout([5, 20, 50], wait="10m")':
        ({"steps": [5, 20, 50], "wait": TEN, "keep": TEN, "user_header": None}, None),
    'Rollout.canary(10, wait="10m")':
        ({"steps": [10], "wait": TEN, "keep": TEN, "user_header": None}, 'Rollout([10], wait="10m")'),
    "Rollout.blue_green()":
        ({"steps": [0], "wait": None, "keep": 6 * TEN, "user_header": None}, 'Rollout([0], wait=None, keep="1h")'),
    "Rollout([5, 20, 50], wait=None)":
        ({"steps": [5, 20, 50], "wait": None, "keep": TEN, "user_header": None}, None),
    'Rollout.canary(keep="0s", user_header="X-User-Id")':  # the arguments that the table does not show
        ({"steps": [10], "wait": TEN, "keep": 0, "user_header": "X-User-Id"},
         'Rollout([10], keep="0s", user_header="X-User-Id")'),
}


def try_it(what, call):
    try:
        value, ok = call()
    except Exception as error:
        value, ok = f"{type(error).__name__} at {getattr(error, 'path', None)}: {error}", False
    print(json.dumps({"what": what, "value": value, "ok": bool(ok)}))


def made(text):
    return eval(text, vars(nca).copy())  # `Rollout` is what the package exports, or a NameError


def declared(text, wire):
    app = nca.App("web", **WEB, rollout=made(text))
    sent = json.loads(json.dumps(app.to_dict()))
    back = nca.App.from_dict(sent)
    same = {"to_dict is the wire format of the plan": sent["rollout"] == wire, "read back equal": back == app,
            "to_dict of it equal": back.to_dict() == sent, "its rollout equal": back.rollout == app.rollout,
            "still a Rollout": type(back.rollout) is nca.Rollout,
            "its fields equal": all(getattr(back.rollout, f) == getattr(app.rollout, f) for f in wire)}
    return same if not all(same.values()) else "unchanged", all(same.values())


def written_out(text, long):
    one, other = nca.App("web", **WEB, rollout=made(text)), nca.App("web", **WEB, rollout=made(long))
    return f"equal to {long}", made(text) == made(long) and one == other and one.to_dict() == other.to_dict()


def read(wire):
    app = nca.App.from_dict({**nca.App("web", **WEB).to_dict(), "rollout": wire})
    return app.to_dict()["rollout"], app.to_dict()["rollout"] == wire


def without():
    data = nca.App("web", **WEB).to_dict()
    return data, "rollout" not in data and nca.App.from_dict(data).to_dict() == data


def differ():
    apps = [nca.App("web", **WEB, rollout=made(text)) for text in FORMS] + [nca.App("web", **WEB)]
    return "no two forms are equal", all(a != b for i, a in enumerate(apps) for b in apps[:i])


print(json.dumps({"what": "sdk", "value": [nca.__version__, nca.__file__], "ok": True}))
try_it("an app without a rollout", without)
for text, (wire, long) in FORMS.items():
    try_it(f"rollout: {text}", lambda: declared(text, wire))
    try_it(f"rollout: the wire format of {text}", lambda: read(wire))
    if long:
        try_it(f"rollout: {text} written out", lambda: written_out(text, long))
try_it("rollout: equality tells the forms apart", differ)
