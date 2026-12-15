#!/usr/bin/env python3
"""PYCOR-005: every spec class round trips through to_dict and from_dict (Python SDK, 1.2.2).

    python3 check.py [--out DIR]        SDK under test: $NCA_SDK_SRC, default sdk/python/src

Expectations come from the record and the documents, not from the SDK source. The corpus (corpus.py) holds a
minimal and a full instance of every declaration class of 1.2.2 (mapping of the record's 13 classes in
corpus.py), more than 36 distinct specs.

  Phase A (in process), for every spec:
     to_dict() holds only JSON types (dict with str keys, list, str, int, float, bool, None) and json.dumps
     accepts it; every call returns a new object (no container shared with the previous answer) and
     mutating the answer, deeply, changes nothing in the spec; from_dict(to_dict()) is equal to the spec,
     of the same class, also through JSON text, and its to_dict() is the same JSON. Because the specs are
     compared by their to_dict(), a field both sides drop would pass: so every keyword given to the
     constructor must also be a key of to_dict(), and every constructor parameter must read back from
     from_dict(to_dict()) with the value it had.
     The "full" instances are checked by the script itself, parameter by parameter: the constructor
     parameter's value is not its signature default, and leaving it out changes the to_dict() (so it is not
     the effective default either). A parameter a full instance leaves out is listed with the value whose
     addition the SDK refuses. Every optional parameter of every class is set in some full instance.
  Phase B (scripted HTTPS endpoint, shared/endpoint.py): cluster.deploy of every deployable spec, alone and in
     batches: the bytes of each POST /v3/deploy parse to {"resources": [{"kind", "spec"}], ...} with each
     spec equal, type for type, to the to_dict() of its argument, and the nested documents (image, routes,
     volumes, scale, rules, secrets, price rules) equal to the nested objects' own to_dict().
     Cluster.resources_from_dict of the sent body returns specs equal to the arguments (the file format of
     `nca deploy -f`: a {"resources": [...]} document).
  Phase C (same endpoint): apps.get/list, jobs.get/list, webhooks.get/list and prices.get return
     from_dict of the answer: an answer holding to_dict() plus read metadata (`version`; for jobs also
     `paused` and `incarnation`) gives an object equal to the spec whose to_dict() is the spec's, the
     metadata kept as read-only attributes and never in to_dict(); fetched objects sent back by deploy
     carry no metadata.
Exit 0 when all hold.
"""

import argparse
import hashlib
import inspect
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
sys.path.insert(0, str(HERE))
from endpoint import Endpoint, ok, use_sdk  # noqa: E402

nca = use_sdk()
import corpus  # noqa: E402

FAILS = []


def fail(phase, what, why):
    FAILS.append((phase, what, why))
    print(f"FAIL {phase} {what}: {why}")


# -- helpers ---------------------------------------------------------------------------------------------
def strict_json(x, path="$"):
    """None when x holds only JSON types, else the path of the first value that does not."""
    t = type(x)
    if x is None or t in (str, int, bool):
        return None
    if t is float:
        return None if x == x and x not in (float("inf"), float("-inf")) else path
    if t is list:
        for i, v in enumerate(x):
            bad = strict_json(v, f"{path}[{i}]")
            if bad:
                return bad
        return None
    if t is dict:
        for k, v in x.items():
            if type(k) is not str:
                return f"{path}.{k!r} (key of type {type(k).__name__})"
            bad = strict_json(v, f"{path}.{k}")
            if bad:
                return bad
        return None
    return f"{path} ({t.__name__})"


def canon(x):
    return json.dumps(x, sort_keys=True, allow_nan=False, separators=(",", ":"))


def containers(x, out=None):
    out = set() if out is None else out
    if type(x) in (dict, list):
        out.add(id(x))
        for v in (x.values() if type(x) is dict else x):
            containers(v, out)
    return out


def wreck(x):
    if type(x) is dict:
        for v in list(x.values()):
            wreck(v)
        x.clear()
        x["wrecked"] = 1
    elif type(x) is list:
        for v in x:
            wreck(v)
        x.clear()
        x.append("wrecked")


def class_of(name):
    return nca.aws.IAM if name == "IAM" else getattr(nca, name)


def short(v, n=60):
    text = repr(v)
    return text if len(text) <= n else text[: n - 3] + "..."


def tree_hash(src: Path) -> str:
    h = hashlib.sha256()
    for path in sorted(src.rglob("*.py")):
        h.update(str(path.relative_to(src)).encode() + b"\0" + path.read_bytes() + b"\0")
    return h.hexdigest()


def optional_params(factory):
    sig = inspect.signature(factory)
    return {n: p for n, p in sig.parameters.items()
            if p.default is not inspect.Parameter.empty
            and p.kind in (inspect.Parameter.KEYWORD_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)}


def attribute_diffs(x, y):
    """Constructor parameters of x's class that x and y hold with different values."""
    out = []
    for name in inspect.signature(type(x)).parameters:
        if hasattr(x, name) and hasattr(y, name):
            before, after = getattr(x, name), getattr(y, name)
            if hasattr(before, "keys") and hasattr(after, "keys"):
                before, after = dict(before), dict(after)
            if before != after:
                out.append(f"the attribute {name} is {short(after)}, it was {short(before)}")
    return out


def is_default(value, default):
    return type(value) is type(default) and value == default


# -- phase A -----------------------------------------------------------------------------------------------
def phase_a(cases, out):
    print("== phase A: in-process round trips ==")
    built = {}
    corpus_rows, optional_rows = [], []
    seen = {}
    for case in cases:
        try:
            x = case.make()
        except Exception as exc:  # noqa: BLE001
            fail("A", case.key, f"construction raised {type(exc).__name__}: {exc}")
            continue
        built[case.key] = x
        want = class_of(case.cls)
        if type(x) is not want:
            fail("A", case.key, f"built a {type(x).__name__}, expected {want.__name__}")
        try:
            d1 = x.to_dict()
            d2 = x.to_dict()
        except Exception as exc:  # noqa: BLE001
            fail("A", case.key, f"to_dict raised {type(exc).__name__}: {exc}")
            continue
        bad = strict_json(d1)
        if type(d1) is not dict or bad:
            fail("A", case.key, f"to_dict is not made of JSON types: {bad or type(d1).__name__}")
            continue
        try:
            text = json.dumps(d1, allow_nan=False)
        except Exception as exc:  # noqa: BLE001
            fail("A", case.key, f"json.dumps refused to_dict: {exc}")
            continue
        if d1 is d2 or containers(d1) & containers(d2):
            fail("A", case.key, "two to_dict() calls share an object")
        if canon(d1) != canon(d2):
            fail("A", case.key, "two to_dict() calls differ")
        wreck(d1)
        after = x.to_dict()
        if canon(after) != canon(d2) or x != case.make():
            fail("A", case.key, "mutating the answer of to_dict() changed the spec")
        d = d2
        # round trip, three ways
        try:
            back = want.from_dict(d)
            again = want.from_dict(json.loads(text))
        except Exception as exc:  # noqa: BLE001
            fail("A", case.key, f"from_dict(to_dict()) raised {type(exc).__name__}: {exc}")
            continue
        if type(back) is not want or back != x or again != x:
            fail("A", case.key, f"from_dict(to_dict()) != spec (object {back == x}, through JSON text {again == x})")
        elif canon(back.to_dict()) != canon(d):
            fail("A", case.key, "from_dict(to_dict()).to_dict() is not the same JSON")
        # equality of the specs compares to_dict() with itself, so a field both sides drop would pass it:
        # every keyword the case gave is a key of to_dict() (v3.md field names are the parameter names), and
        # every constructor parameter reads back from from_dict(to_dict()) with the value it had
        for name in case.kw():
            if name not in d:
                fail("A", case.key, f"the field {name} given to the constructor is not in to_dict()")
        for why in attribute_diffs(x, back):
            fail("A", case.key, f"after from_dict(to_dict()) {why}")
        probe = json.loads(text)
        copy = want.from_dict(probe)
        wreck(probe)
        if copy.to_dict() != d:
            fail("A", case.key, "mutating the input of from_dict changed the object it returned")
        key = (case.cls, canon(d))
        if key in seen:
            fail("A", case.key, f"same spec as {seen[key]}")
        seen[key] = case.key
        corpus_rows.append((case.key, case.cls, case.role, type(x).__name__, hashlib.sha256(canon(d).encode()).hexdigest()[:16],
                            len(text), case.note))

        # every optional parameter of a full instance
        if case.role == "full":
            for name, p in optional_params(case.factory).items():
                kwargs = case.kw()
                if name in case.excl:
                    if name in kwargs and not is_default(kwargs[name], p.default):
                        fail("A", case.key, f"{name} is declared excluded but the case sets it")
                    probe_value = case.excl[name]
                    try:
                        case.make(add={name: probe_value})
                        fail("A", case.key, f"{name}={short(probe_value)} is accepted: the exclusion is not shown")
                        optional_rows.append((case.key, name, "excluded", short(p.default), "accepted by the SDK", ""))
                    except nca.ValidationError as exc:
                        optional_rows.append((case.key, name, "excluded", short(p.default),
                                              f"adding {short(probe_value, 40)} is refused: {exc.message[:90]}", ""))
                    continue
                if name not in kwargs:
                    fail("A", case.key, f"optional parameter {name} is not set in a full instance")
                    continue
                value = kwargs[name]
                if is_default(value, p.default):
                    fail("A", case.key, f"{name} is set to its default {short(p.default)}")
                try:
                    effective = case.make(drop=name).to_dict() != d
                except nca.ValidationError:
                    effective = True  # without it the instance cannot be built: it is required in this mode
                if not effective:
                    fail("A", case.key, f"leaving {name} out gives the same to_dict(): the value is the effective default")
                optional_rows.append((case.key, name, "set", short(p.default), short(value), "yes" if effective else "NO"))
    # coverage: every optional parameter of every class is set to a non-default value in some full instance
    coverage = []
    for cls_name in sorted({c.cls for c in cases}):
        params = optional_params(class_of(cls_name))
        for name, p in params.items():
            users = [c.key for c in cases if c.role == "full" and c.cls == cls_name and name in c.kw() and name not in c.excl
                     and name in optional_params(c.factory) and not is_default(c.kw()[name], optional_params(c.factory)[name].default)]
            coverage.append((cls_name, name, short(p.default), len(users), users[0] if users else ""))
            if not users:
                fail("A", cls_name, f"optional parameter {name} is never set to a non-default value in a full instance")
    # the cases the record names
    by = {c.key: c for c in cases}
    made = built
    named = {
        "Metric factories cpu, memory, custom": {made.get("Metric.cpu/min") and made["Metric.cpu/min"].type,
                                                 made.get("Metric.memory/min") and made["Metric.memory/min"].type,
                                                 made.get("Metric.custom/min") and made["Metric.custom/min"].type} == {"cpu", "memory", "custom"},
        "Autoscale without rules (rules not passed)": "rules" not in by["Autoscale/min"].kw() and len(made["Autoscale/min"].rules) == 1,
        "Autoscale with rules": "rules" in by["Autoscale/rules"].kw(),
        "App scale as int": any(type(made[k].scale) is int for k in made if k.startswith("App/")),
        "App scale as Autoscale": any(isinstance(made[k].scale, nca.Autoscale) for k in made if k.startswith("App/")),
        "handler-only App (Job with on= and nothing else)": bool(made["Job/handler-only"].on) and made["Job/handler-only"].schedule is None,
        "volumes keyed by container path": any(made[k].volumes and all(p.startswith("/") for p in made[k].volumes)
                                               for k in made if k.startswith("App/")),
        "Price(match=None) passed explicitly": by["Price/match-none"].kw()["match"] is None,
    }
    for what, held in named.items():
        if not held:
            fail("A", "named case", f"{what} is not in the corpus")
    # the 10 composite apps: every seed a different app, every feature present in some seed, one line each
    composites = [(c, built[c.key]) for c in cases if c.role == "composite" and c.key in built]
    features = set()
    for c, app in composites:
        print("  " + corpus.composite_summary(app))
        features |= corpus.composite_features(app)
    if len(composites) != 10:
        fail("A", "composites", f"{len(composites)} composite apps built, expected 10 (seeds 1 to 10)")
    apart = {canon({k: v for k, v in app.to_dict().items() if k != "id"}) for c, app in composites}
    if len(apart) != len(composites):
        fail("A", "composites", f"only {len(apart)} different apps apart from the id")
    for c, app in composites:  # the same seed gives the same app
        if c.make().to_dict() != app.to_dict():
            fail("A", c.key, "the generator is not deterministic for its seed")
    missing = [f for f in corpus.FEATURES if f not in features]
    if missing:
        fail("A", "composites", f"no seed uses: {missing}")
    print(f"phase A: composite features used by some seed: {len(features)} of {len(corpus.FEATURES)}; "
          f"different apps apart from the id: {len(apart)} of {len(composites)}")
    classes = sorted({c.cls for c in cases})
    print(f"phase A: {len(cases)} specs ({sum(1 for c in cases if c.role == 'min')} minimal, "
          f"{sum(1 for c in cases if c.role == 'full')} full, {sum(1 for c in cases if c.role == 'other')} other, "
          f"{sum(1 for c in cases if c.role == 'composite')} composite) "
          f"of {len(classes)} classes {classes}; {len(seen)} distinct")
    if len(cases) < 36 or len(seen) != len(cases):
        fail("A", "corpus", f"{len(cases)} specs, {len(seen)} distinct; the record needs at least 36, all distinct")
    for what, held in named.items():
        print(f"  named case: {what}: {'yes' if held else 'NO'}")
    with open(out / "corpus.tsv", "w", encoding="utf-8") as f:
        f.write("key\tclass\trole\ttype built\tsha256(to_dict)[:16]\tbytes of JSON\tnote\n")
        f.writelines("\t".join(map(str, r)) + "\n" for r in corpus_rows)
    with open(out / "optional-fields.tsv", "w", encoding="utf-8") as f:
        f.write("full instance\tparameter\tstate\tsignature default\tvalue given / refusal of the excluded value\tleaving it out changes to_dict()\n")
        f.writelines("\t".join(r) + "\n" for r in optional_rows)
        f.write("\ncoverage\tclass\tparameter\tdefault\tfull instances setting it\tfirst\n")
        f.writelines("coverage\t" + "\t".join(map(str, r)) + "\n" for r in coverage)
    print(f"phase A: {len(optional_rows)} optional-parameter rows, {len(coverage)} class parameters, all covered: "
          f"{all(r[3] for r in coverage)}")
    return built


# -- phase B -----------------------------------------------------------------------------------------------
def nested(x, spec):
    """The nested documents of a deploy body equal the nested objects' own to_dict(); the reasons it differs."""
    why = []

    def eq(a, b, label):
        if canon(a) != canon(b):
            why.append(f"{label}: body {short(a, 80)} != object {short(b, 80)}")

    name = type(x).__name__
    if name in ("App", "Job"):
        if isinstance(x.image, nca.PrivateImage):
            eq(spec["image"], x.image.to_dict(), "image")
            eq(spec["image"]["credentials"], x.image.credentials.to_dict(), "image.credentials")
        else:
            eq(spec["image"], x.image, "image")
        for k, v in x.env.items():
            eq(spec["env"][k], v.to_dict() if isinstance(v, nca.Secret) else v, f"env.{k}")
        for k, v in x.files.items():
            eq(spec["files"][k], v.to_dict() if isinstance(v, nca.Secret) else v, f"files.{k}")
    if name == "App":
        for i, route in enumerate(x.routes):
            eq(spec["routes"][i], route.to_dict(), f"routes[{i}]")
        for path, volume in x.volumes.items():
            eq(spec["volumes"][path], volume.to_dict(), f"volumes.{path}")
        if isinstance(x.scale, nca.Autoscale):
            eq({k: v for k, v in spec["scale"].items() if k != "rules"}, {k: v for k, v in x.scale.to_dict().items() if k != "rules"}, "scale")
            for i, rule in enumerate(x.scale.rules):
                eq(spec["scale"]["rules"][i], rule.to_dict(), f"scale.rules[{i}]")
        else:
            eq(spec["scale"], x.scale, "scale")
    if name == "Webhook":
        eq(spec["secret"], x.secret.to_dict(), "secret")
    if name == "PriceSheet":
        for i, rule in enumerate(x.rules):
            eq(spec["rules"][i], rule.to_dict(), f"rules[{i}]")
    return why


DEPLOYMENT = {"id": "dep-1", "kind": "batch", "resource_id": "web", "app_id": "web", "revision": 3, "action": "created", "changes": []}


def phase_b(built, cases, out):
    print("== phase B: deploy bodies on the scripted endpoint ==")
    deployable = [(c, built[c.key]) for c in cases if c.key in built and c.cls in corpus.KINDS]
    requests = 0
    checked = 0

    def check_body(label, sent, args):
        nonlocal checked
        body = json.loads(sent.body)
        if set(body) != {"resources", "refresh_images", "dry_run", "adopt"}:
            fail("B", label, f"envelope keys {sorted(body)}")
        if len(body["resources"]) != len(args):
            fail("B", label, f"{len(body['resources'])} documents for {len(args)} arguments")
            return body
        for entry, x in zip(body["resources"], args):
            if set(entry) != {"kind", "spec"}:
                fail("B", label, f"entry keys {sorted(entry)}")
            kind = corpus.KINDS[type(x).__name__]
            if entry.get("kind") != kind:
                fail("B", label, f"kind {entry.get('kind')!r}, expected {kind!r}")
            if canon(entry["spec"]) != canon(x.to_dict()):
                fail("B", f"{label} {type(x).__name__}", f"spec in the body differs from to_dict(): {canon(entry['spec'])[:100]} vs {canon(x.to_dict())[:100]}")
            for reason in nested(x, entry["spec"]):
                fail("B", f"{label} {type(x).__name__}", reason)
            checked += 1
        try:
            decoded = nca.Cluster.resources_from_dict({"resources": body["resources"]})  # the file of `nca deploy -f`
        except Exception as exc:  # noqa: BLE001
            fail("B", label, f"resources_from_dict(body) raised {type(exc).__name__}: {exc}")
        else:
            if len(decoded) != len(args) or any(a != b or type(a) is not type(b) for a, b in zip(decoded, args)):
                fail("B", label, "resources_from_dict(body) is not equal to the arguments")
        return body

    with Endpoint() as ep:
        ep.on("POST", "/v3/deploy", ok(DEPLOYMENT))
        with nca.Cluster(ep.url, api_key=ep.api_key) as cluster:
            def deploy(label, *args):
                nonlocal requests
                before = len(ep.log)
                try:
                    cluster.deploy(*args)
                except Exception as exc:  # noqa: BLE001
                    fail("B", label, f"deploy raised {type(exc).__name__}: {exc}")
                    return None
                posts = [r for r in ep.log[before:] if r.method == "POST" and r.path == "/v3/deploy"]
                if len(posts) != 1:
                    fail("B", label, f"{len(posts)} POST /v3/deploy requests, expected 1")
                    return None
                requests += 1
                return check_body(label, posts[0], args)

            # alone: one request, one document per spec
            for c, x in deployable:
                deploy(c.key, x)
            # a batch of 3 apps is one request with 3 documents
            apps = [x for c, x in deployable if c.cls == "App"][:3]
            body = deploy("batch of 3 apps", *apps)
            if body is not None and len(body["resources"]) != 3:
                fail("B", "batch of 3 apps", f"{len(body['resources'])} documents")
            # every app, job and webhook, one price sheet and one machine scale in one batch
            everything = [x for c, x in deployable if c.cls in ("App", "Job", "Webhook")]
            everything += [next(x for c, x in deployable if c.cls == "PriceSheet"), next(x for c, x in deployable if c.cls == "MachineScale")]
            body = deploy("one batch of every kind", *everything)
            if body is not None:
                (out / "deploy-batch-body.json").write_text(json.dumps(body, indent=1, sort_keys=True) + "\n", encoding="utf-8")
                print(f"phase B: the batch body is {len(json.dumps(body))} bytes, {len(body['resources'])} documents")
        if ep.failed_connections:
            fail("B", "connections", f"{ep.failed_connections} failed: {ep.failed}")
    print(f"phase B: {requests} deploy requests, {checked} documents compared with to_dict() and with their nested to_dict()")


# -- phase C -----------------------------------------------------------------------------------------------
READS = {  # class -> (get path, list path, get call, list call)
    "App": ("/v3/apps/{id}", "/v3/apps", lambda c, id: c.apps.get(id), lambda c: c.apps.list()),
    "Job": ("/v3/jobs/{id}", "/v3/jobs", lambda c, id: c.jobs.get(id), lambda c: c.jobs.list()),
    "Webhook": ("/v3/webhooks/{id}", "/v3/webhooks", lambda c, id: c.webhooks.get(id), lambda c: c.webhooks.list()),
    "PriceSheet": ("/v3/prices", "/v3/prices", lambda c, id: c.prices.get(), None),
}


def phase_c(built, cases):
    print("== phase C: reads return from_dict of the answer ==")
    reads = 0
    with Endpoint() as ep:
        ep.on("POST", "/v3/deploy", ok(DEPLOYMENT))
        with nca.Cluster(ep.url, api_key=ep.api_key) as cluster:
            for cls_name, (get_path, list_path, get, lst) in READS.items():
                group = [(c, built[c.key]) for c in cases if c.cls == cls_name and c.key in built]
                answers = []
                for n, (c, x) in enumerate(group, 1):
                    meta = {"version": 10 + n}
                    if cls_name == "Job":
                        meta.update(paused=bool(n % 2), incarnation=n)
                    answers.append({**x.to_dict(), **meta})
                # get: the answer carries read metadata
                for (c, x), answer in zip(group, answers):
                    meta = {k: answer[k] for k in ("version", "paused", "incarnation") if k in answer}
                    ep.on("GET", get_path.format(id=getattr(x, "id", "")), ok(answer))
                    before = len(ep.log)
                    try:
                        got = get(cluster, getattr(x, "id", ""))
                    except Exception as exc:  # noqa: BLE001
                        fail("C", c.key, f"get raised {type(exc).__name__}: {exc}")
                        continue
                    reads += 1
                    expect = type(x).from_dict({k: v for k, v in answer.items() if k not in meta})
                    seen = [r.path for r in ep.log[before:] if r.method == "GET" and r.path != "/v3/info"]
                    if seen != [get_path.format(id=getattr(x, "id", ""))]:
                        fail("C", c.key, f"get requested {seen}")
                    if type(got) is not type(x) or got != x or got != expect:
                        fail("C", c.key, "the object returned is not from_dict of the answer / not equal to the spec")
                    for why in attribute_diffs(x, got):
                        fail("C", c.key, f"the fetched object differs from the spec: {why}")
                    if canon(got.to_dict()) != canon(x.to_dict()) or any(k in got.to_dict() for k in ("version", "paused", "incarnation")):
                        fail("C", c.key, "to_dict() of the fetched object adds, drops or renames a field, or holds read metadata")
                    if getattr(got, "version", None) != meta["version"]:
                        fail("C", c.key, f"version {getattr(got, 'version', None)!r}, served {meta['version']!r}")
                    if cls_name == "Job" and (got.paused, got.incarnation) != (meta["paused"], meta["incarnation"]):
                        fail("C", c.key, f"paused/incarnation {(got.paused, got.incarnation)!r}, served {(meta['paused'], meta['incarnation'])!r}")
                    # the answer without read metadata
                    ep.on("GET", get_path.format(id=getattr(x, "id", "")), ok(x.to_dict()))
                    bare = get(cluster, getattr(x, "id", ""))
                    reads += 1
                    if bare != x or canon(bare.to_dict()) != canon(x.to_dict()) or getattr(bare, "version", 0) is not None:
                        fail("C", c.key, "an answer without read metadata is not read back as the spec with version None")
                    # sending a fetched declaration back carries no metadata
                    ep.on("POST", "/v3/deploy", ok(DEPLOYMENT))
                    before = len(ep.log)
                    cluster.deploy(got)
                    sent = json.loads(next(r for r in ep.log[before:] if r.path == "/v3/deploy").body)["resources"][0]["spec"]
                    if canon(sent) != canon(x.to_dict()):
                        fail("C", c.key, "deploying the fetched declaration sent something other than to_dict()")
                # list
                if lst is not None:
                    ep.on("GET", list_path, ok({"items": answers}))
                    try:
                        listed = lst(cluster)
                    except Exception as exc:  # noqa: BLE001
                        fail("C", cls_name, f"list raised {type(exc).__name__}: {exc}")
                        continue
                    reads += 1
                    if len(listed) != len(group) or any(type(a) is not type(x) or a != x or canon(a.to_dict()) != canon(x.to_dict())
                                                        for a, (c, x) in zip(listed, group)):
                        fail("C", cls_name, "list does not return the specs, in order, each equal to its answer's from_dict")
                    if [a.version for a in listed] != [ans["version"] for ans in answers]:
                        fail("C", cls_name, "list: versions differ from the answers")
        if ep.failed_connections:
            fail("C", "connections", f"{ep.failed_connections} failed: {ep.failed}")
    print(f"phase C: {reads} reads")


def observations(cases, built):
    """Not pass/fail: how the SDK treats read metadata handed to from_dict, and a webhook without a secret."""
    print("== observations ==")
    app = built["App/min"]
    try:
        nca.App.from_dict({**app.to_dict(), "version": 3})
        print("App.from_dict(to_dict() + version) is accepted")
    except nca.ValidationError as exc:
        print(f"App.from_dict(to_dict() + version) raises ValidationError at {exc.path!r}: {exc.message}")
    hook = built["Webhook/min"].to_dict()
    hook.pop("secret")
    try:
        nca.Webhook.from_dict(hook)
        print("Webhook.from_dict(without secret) is accepted")
    except nca.ValidationError as exc:
        print(f"Webhook.from_dict(without secret) raises ValidationError at {exc.path!r}: {exc.message}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default=str(HERE.parent.parent / "evidence" / "assets" / "PYCOR-005"))
    out = Path(parser.parse_args().out)
    out.mkdir(parents=True, exist_ok=True)
    src = Path(nca.__file__).parent
    print(f"sdk {nca.__version__} from {src} tree sha256 {tree_hash(src)}")
    print("mapping of the record's classes:")
    for old, new, why in corpus.MAPPING:
        print(f"  {old:11} -> {new:18} {why}")
    cases = corpus.build_cases(nca)
    built = phase_a(cases, out)
    phase_b(built, cases, out)
    phase_c(built, cases)
    observations(cases, built)
    print(f"{'PASS' if not FAILS else 'FAIL'}: {len(FAILS)} failures")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
