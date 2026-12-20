#!/usr/bin/env python3
"""EDGE-012: the corpus of dangling-reference documents (declarations of API v3), and what resolves each of them.

Every case is one ``cluster.deploy(*doc)`` call: ``doc()`` builds the resources, ``names`` are the strings of which one must be in the
refusal's message (the missing name), ``path`` is the field the refusal must name (``resources[i].<field>``; ``path_has`` for a case
whose record sentence names a field only by its kind), ``resolve`` the steps that make the reference resolve (the twin is the same
document sent after them). ``python3 corpus.py [FILE]`` writes the documents as JSON (no cluster needed).

Reading of the record's seven kinds on 1.2.2 (README reading table and ``expectations.md``): a ``Secret`` in the env of an app, of a cron
(a scheduled ``Job``) and of a handler (a ``Job`` with ``on``); a ``shared`` volume with no volume handler (a ``Job`` with
``infrastructure=True`` on the five ``volume.*`` events); a connection target (``connects_to`` entry of an app); a connection source
(not expressible, see D19); a cron ``app_id`` (``connects_to`` of a scheduled ``Job``).
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from lib import KW, nca  # noqa: E402

SLEEP = ["sleep", "100000"]
NEVER = "0 3 29 2 *"  # 29 February at 03:00 with a weekday that never matches: a schedule that does not fire during the run
EVENT = ["machine.joined"]
VOLUME_EVENTS = ["volume.create", "volume.attach", "volume.detach", "volume.resize", "volume.delete"]
READS = ["sh", "-c", 'test -n "$K" && sleep 100000']  # exits non-zero when its secret is not in its environment


def app(i, **kw):
    kw.setdefault("port", None)
    kw.setdefault("command", SLEEP)
    kw.setdefault("scale", 0)
    return nca.App(i, **{**KW, **kw})


def target(i):
    """An app another app may connect to: it needs a primary port."""
    return app(i, port=8080)


def job(i, **kw):
    kw.setdefault("command", SLEEP)
    return nca.Job(i, **{**KW, **kw})


def sec(name):
    return nca.Secret(name)


@dataclass
class Case:
    id: str
    kind: str  # one of the record's kinds, or "extra"
    title: str
    doc: Callable[[], list]
    names: list  # one of these strings is the missing name
    path: str | None = None  # the exact field path of the refusal (SDK and raw API); the CLI message must contain it
    path_has: str | None = None  # or: the path (or the message) must contain this
    code: str = "invalid"
    cli: bool = False  # also sent with ``nca deploy -f -`` on each controller
    resolve: list = field(default_factory=list)  # ("secret", name) | ("deploy", callable -> list of declarations) | ("handler",)
    ready: str | None = None  # the app of the twin that must become ready
    refs: list = field(default_factory=list)  # (collection, id, name): after the twin the declaration of id names ``name``
    new_ids: list = field(default_factory=list)  # ids of the document that must not exist after a refusal
    pre: Callable[[], list] | None = None  # declarations deployed before the case (the case changes an existing declaration)
    last: bool = False  # run after all the others (it changes what the others need: a volume handler)


def cases() -> list[Case]:
    out: list[Case] = []
    add = out.append
    # ---- kind 1: a Secret in the env of an app
    add(Case("D01", "secret-app", "app env names a missing secret", lambda: [app("d01a", env={"K": sec("e012s01")})],
             ["e012s01"], 'resources[0].env["K"]', cli=True, resolve=[("secret", "e012s01")],
             refs=[("apps", "d01a", "e012s01")], new_ids=["d01a"]))
    add(Case("D02", "secret-app", "the same, an app that would run a pod (scale 1)",
             lambda: [app("d02a", scale=1, command=READS, env={"K": sec("e012s02")})],
             ["e012s02"], 'resources[0].env["K"]', cli=True, resolve=[("secret", "e012s02")], ready="d02a",
             refs=[("apps", "d02a", "e012s02")], new_ids=["d02a"]))
    add(Case("D03", "secret-app", "3-app batch, the bad app is the second",
             lambda: [app("d03a"), app("d03b", env={"K": sec("e012s03")}), app("d03c")],
             ["e012s03"], 'resources[1].env["K"]', cli=True, resolve=[("secret", "e012s03")],
             refs=[("apps", "d03b", "e012s03")], new_ids=["d03a", "d03b", "d03c"]))
    add(Case("D04", "secret-app", "3-app batch, the bad app is the first",
             lambda: [app("d04a", env={"K": sec("e012s04")}), app("d04b"), app("d04c")],
             ["e012s04"], 'resources[0].env["K"]', resolve=[("secret", "e012s04")],
             refs=[("apps", "d04a", "e012s04")], new_ids=["d04a", "d04b", "d04c"]))
    add(Case("D05", "secret-app", "3-app batch, the bad app is the third",
             lambda: [app("d05a"), app("d05b"), app("d05c", env={"K": sec("e012s05")})],
             ["e012s05"], 'resources[2].env["K"]', resolve=[("secret", "e012s05")],
             refs=[("apps", "d05c", "e012s05")], new_ids=["d05a", "d05b", "d05c"]))
    add(Case("D06", "secret-app", "a secret in a file of an app (files, not env)",
             lambda: [app("d06a", files={"/etc/e012": sec("e012s06")})],
             ["e012s06"], 'resources[0].files["/etc/e012"]', resolve=[("secret", "e012s06")],
             refs=[("apps", "d06a", "e012s06")], new_ids=["d06a"]))
    add(Case("D07", "secret-app", "an app that exists is redeployed with a missing secret (the state it would leave)",
             lambda: [app("d07a", env={"K": sec("e012s07b")})],
             ["e012s07b"], 'resources[0].env["K"]', resolve=[("secret", "e012s07b")],
             refs=[("apps", "d07a", "e012s07b")],
             pre=lambda: [app("d07a", env={"K": sec("e012s07a")})]))
    # ---- kind 2: a Secret in the env of a cron (a scheduled job)
    add(Case("D08", "secret-cron", "scheduled job env names a missing secret",
             lambda: [job("d08j", schedule=NEVER, env={"K": sec("e012s08")})],
             ["e012s08"], 'resources[0].env["K"]', cli=True, resolve=[("secret", "e012s08")],
             refs=[("jobs", "d08j", "e012s08")], new_ids=["d08j"]))
    add(Case("D09", "secret-cron", "3-resource batch, the bad scheduled job is the second",
             lambda: [app("d09a"), job("d09j", schedule=NEVER, env={"K": sec("e012s09")}), app("d09c")],
             ["e012s09"], 'resources[1].env["K"]', cli=True, resolve=[("secret", "e012s09")],
             refs=[("jobs", "d09j", "e012s09")], new_ids=["d09a", "d09j", "d09c"]))
    # ---- kind 3: a Secret in the env of a handler (a job with ``on``)
    add(Case("D10", "secret-handler", "event job env names a missing secret",
             lambda: [job("d10h", on=EVENT, env={"K": sec("e012s10")})],
             ["e012s10"], 'resources[0].env["K"]', cli=True, resolve=[("secret", "e012s10")],
             refs=[("jobs", "d10h", "e012s10")], new_ids=["d10h"]))
    add(Case("D11", "secret-handler", "3-resource batch, the bad event job is the third",
             lambda: [app("d11a"), app("d11b"), job("d11h", on=EVENT, env={"K": sec("e012s11")})],
             ["e012s11"], 'resources[2].env["K"]', cli=True, resolve=[("secret", "e012s11")],
             refs=[("jobs", "d11h", "e012s11")], new_ids=["d11a", "d11b", "d11h"]))
    # ---- kind 5/6: the target of a connection (connects_to of an app)
    add(Case("D13", "connection-target", "app connects_to an app that does not exist",
             lambda: [app("d13a", connects_to=["e012t13"])],
             ["e012t13"], "resources[0].connects_to", resolve=[("deploy", lambda: [target("e012t13")])],
             refs=[("apps", "d13a", "e012t13")], new_ids=["d13a"]))
    add(Case("D14", "connection-target", "the same through the UDP form of the entry",
             lambda: [app("d14a", connects_to=["e012t14/udp"])],
             ["e012t14"], "resources[0].connects_to", resolve=[("deploy", lambda: [target("e012t14")])],
             refs=[("apps", "d14a", "e012t14")], new_ids=["d14a"]))
    add(Case("D15", "connection-target", "an app that exists is redeployed with a grant to a missing app (the state it would leave)",
             lambda: [app("d15a", connects_to=["e012t15"])],
             ["e012t15"], "resources[0].connects_to", resolve=[("deploy", lambda: [target("e012t15")])],
             refs=[("apps", "d15a", "e012t15")], pre=lambda: [app("d15a")]))
    # ---- kind 7: the app a cron names (connects_to of a scheduled job; a job has no app_id)
    add(Case("D16", "cron-app", "scheduled job connects_to an app that does not exist",
             lambda: [job("d16j", schedule=NEVER, connects_to=["e012t16"])],
             ["e012t16"], "resources[0].connects_to", resolve=[("deploy", lambda: [target("e012t16")])],
             refs=[("jobs", "d16j", "e012t16")], new_ids=["d16j"]))
    add(Case("D17", "extra", "event job connects_to an app that does not exist",
             lambda: [job("d17h", on=EVENT, connects_to=["e012t17"])],
             ["e012t17"], "resources[0].connects_to", resolve=[("deploy", lambda: [target("e012t17")])],
             refs=[("jobs", "d17h", "e012t17")], new_ids=["d17h"]))
    add(Case("D18", "extra", "manual job connects_to an app that does not exist",
             lambda: [job("d18j", connects_to=["e012t18"])],
             ["e012t18"], "resources[0].connects_to", resolve=[("deploy", lambda: [target("e012t18")])],
             refs=[("jobs", "d18j", "e012t18")], new_ids=["d18j"]))
    # ---- extras of 1.2.2: other places that hold a secret reference
    add(Case("D20", "extra", "the password of a private image's login names a missing secret",
             lambda: [app("d20a", image=nca.PrivateImage(KW["image"], credentials=nca.Login(username="e012bot", password=sec("e012s20"))))],
             ["e012s20"], "resources[0].image.credentials.password", resolve=[("secret", "e012s20")],
             refs=[("apps", "d20a", "e012s20")], new_ids=["d20a"]))
    add(Case("D21", "extra", "a webhook's signing secret names a missing secret",
             lambda: [nca.Webhook("d21w", url="https://hooks.example.test/e012", events=["machine.lost"], secret=sec("e012s21"))],
             ["e012s21"], "resources[0].secret.secret", resolve=[("secret", "e012s21")],
             refs=[("webhooks", "d21w", "e012s21")], new_ids=["d21w"]))
    # ---- kind 4: a shared volume while no volume handler exists (run last: the twin declares the handler)
    add(Case("D12", "shared-volume", "app with a shared volume, no volume handler in the cluster",
             lambda: [app("d12a", volumes={"/data": nca.Volume("d12v", type="shared")})],
             ["d12v", "volume.create"], None, path_has="volumes", resolve=[("handler",)],
             refs=[("apps", "d12a", "d12v")], new_ids=["d12a"], last=True))
    add(Case("D12b", "extra", "the same with a persistent volume (an external one needs the same handler)",
             lambda: [app("d12b", volumes={"/data": nca.Volume("d12pv", type="persistent", size="1Gi")})],
             ["d12pv", "volume.create"], None, path_has="volumes", resolve=[("handler",)],
             refs=[("apps", "d12b", "d12pv")], new_ids=["d12b"], last=True))
    return out


def handler_job():
    """The volume handler: an infrastructure job on the five volume events (the cluster's volume responder)."""
    return job("d12vh", on=VOLUME_EVENTS, infrastructure=True)


def kinds_of(doc):
    return [{"kind": {nca.App: "app", nca.Job: "job", nca.Webhook: "webhook"}[type(r)], "spec": r.to_dict()} for r in doc]


if __name__ == "__main__":
    dest = Path(sys.argv[1]) if len(sys.argv) > 1 else HERE / "corpus.json"
    rows = []
    for c in cases():
        rows.append(dict(id=c.id, kind=c.kind, title=c.title, names=c.names, path=c.path, path_has=c.path_has, code=c.code, cli=c.cli,
                         resolve=[s[0] if s[0] == "handler" else {"secret": s[1]} if s[0] == "secret" else
                                  {"deploy": kinds_of(s[1]())} for s in c.resolve],
                         before=kinds_of(c.pre()) if c.pre else None, resources=kinds_of(c.doc())))
    dest.write_text(json.dumps(rows, indent=1, sort_keys=True) + "\n")
    print(f"{len(rows)} documents written to {dest}")
