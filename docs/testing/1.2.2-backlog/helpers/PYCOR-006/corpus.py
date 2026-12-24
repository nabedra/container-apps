"""The corpus of PYCOR-006: 60 declarations, 20 valid and 40 with exactly one defect each. Standard library only.

    import corpus
    cases = corpus.build(image="172.31.241.29:5000/live/busybox:stable", secret="p6-sec")

Each case is a dict: ``id`` (V01..V20, I01..I40), ``valid`` (bool), ``kind`` ("app", "job" or "webhook": the ``kind`` of the
deploy item and the SDK class App, Job or Webhook), ``doc`` (the JSON document: the ``spec`` of the item, wire form: sizes in bytes,
durations in milliseconds), ``rule`` (the kind of defect, a short phrase; valid cases say what they hold), ``klass`` (the spec class
the rule belongs to) and for an invalid case ``base`` (the valid case it was cut from), ``defect`` (the field path of the defect),
``twin`` (the same document without the edit, new id).
"""
import copy

MiB = 1 << 20
GiB = 1 << 30


def _valid(image, secret):
    """The 20 valid documents, in the order they are sent (V11 names V01)."""
    img = image
    v = []

    def add(cid, kind, doc, rule, klass="App"):
        v.append({"id": cid, "valid": True, "kind": kind, "doc": doc, "rule": rule, "klass": klass})

    add("V01", "app", {"id": "p6-v01", "image": img, "port": 8080, "scale": 0}, "minimal app, scale 0")
    add("V02", "app", {"id": "p6-v02-" + "a" * 56, "image": img, "scale": 0}, "id of 63 characters")
    add("V03", "app", {"id": "q", "image": img, "scale": 0}, "id of 1 character")
    add("V04", "app", {"id": "p6-v04", "image": img, "port": 8080, "scale": 0,
                       "routes": [{"domain": "p6-v04.example.com", "path": "/", "https": False}]}, "route, https false", "Route")
    add("V05", "app", {"id": "p6-v05", "image": img, "port": 8080, "scale": 0,
                       "routes": [{"domain": "p6-v05.example.com", "path": "/a", "https": "internal"},
                                  {"domain": "p6-v05.example.com", "path": "/a/b", "https": False}]},
        "two routes, one domain, paths /a and /a/b, https internal", "Route")
    add("V06", "app", {"id": "p6-v06", "image": img, "scale": 0,
                       "volumes": {"/data": {"name": "data", "type": "ephemeral"},
                                   "/cache": {"name": "cache", "type": "local", "size": GiB, "retain": False}}},
        "an ephemeral and a local volume with size 1 GiB", "Volume")
    add("V07", "app", {"id": "p6-v07", "image": img, "scale": 0,
                       "env": {"_A1": "x", "TOKEN": {"secret": secret}},
                       "files": {"/etc/p6/app.conf": "key=value"}},
        "env names _A1 and a Secret reference, a file", "Secret")
    add("V08", "app", {"id": "p6-v08", "image": img, "scale": 0,
                       "labels": {"k" * 63: "v" * 255, "team": "x"}, "requires": {"zone": "a"}},
        "label key of 63 characters, value of 255", "App")
    add("V09", "app", {"id": "p6-v09", "image": img, "scale": 0, "command": ["sleep", "3600"], "port": 8080,
                       "health": "/healthz", "metrics_port": 9090, "stop_timeout": 5000},
        "command, health, metrics_port, stop_timeout", "App")
    add("V10", "app", {"id": "p6-v10", "image": img, "scale": 0, "reserved_cpu": 0.001, "max_cpu": 0.5,
                       "reserved_memory": 6 * MiB, "max_memory": 12 * MiB},
        "reserved_cpu 0.001, reserved_memory 6Mi, max above reserved", "App")
    add("V11", "app", {"id": "p6-v11", "image": img, "scale": 0, "connects_to": ["p6-v01"]},
        "connects_to another app", "App")
    add("V12", "app", {"id": "p6-v12", "image": img, "port": 8080,
                       "scale": {"min": 0, "max": 2},
                       "routes": [{"domain": "p6-v12.example.com", "path": "/", "https": False}]},
        "Autoscale min 0 with a route", "Autoscale")
    add("V13", "app", {"id": "p6-v13", "image": img,
                       "scale": {"min": 0, "max": 3, "rules": [
                           {"type": "custom", "name": "queue_depth", "target": 10, "aggregation": "total",
                            "source": "external", "max_age": 60000}]}},
        "Autoscale min 0 with an external total metric, no route", "Metric")
    add("V14", "app", {"id": "p6-v14", "image": img, "port": None, "scale": 0}, "worker without a port", "App")
    add("V15", "job", {"id": "p6-v15", "image": img, "command": ["true"]}, "manual job", "Job")
    add("V16", "job", {"id": "p6-v16", "image": img, "command": ["true"], "schedule": "0 3 * * *",
                       "timezone": "Europe/Madrid"}, "cron schedule with a time zone", "Job")
    add("V17", "job", {"id": "p6-v17", "image": img, "command": ["true"], "on": ["certificate.added"]},
        "event job", "Job")
    add("V18", "webhook", {"id": "p6-v18", "url": "https://hook.example.test/p6", "events": ["certificate.added"],
                           "secret": {"secret": secret}}, "webhook with a secret reference", "Webhook")
    add("V19", "app", {"id": "p6-v19", "image": img, "scale": 0, "max_runtime": 3600000, "stop_timeout": 1000},
        "max_runtime 1h", "App")
    add("V20", "app", {"id": "p6-v20", "image": img, "port": 8080, "scale": 0, "labels": {"a.b_c-d": ""},
                       "routes": [{"domain": "p6-v20.example.com", "path": "/", "https": "internal"}]},
        "empty label value, label key with . _ -, route / internal", "Route")
    return v


def _app_scale(**kw):
    return kw


def _invalid(valid, image, secret):
    """The 40 invalid documents: (id, base, rule, klass, defect, edit)."""
    by = {c["id"]: c for c in valid}
    self_id = lambda n: f"p6-i{n:02d}"
    rows = []

    def add(n, base, klass, rule, defect, edit):
        rows.append((n, base, klass, rule, defect, edit))

    # App: id and image
    add(1, "V01", "App", "id with an upper-case letter", "id", lambda d: d.update(id="P6-I01"))
    add(2, "V01", "App", "id of 64 characters", "id", lambda d: d.update(id="p6-i02-" + "a" * 57))
    add(3, "V01", "App", "image with an upper-case repository", "image", lambda d: d.update(image="Busybox:latest"))
    add(4, "V01", "App", "image with a space", "image", lambda d: d.update(image="busybox latest"))
    # App: workload fields
    add(5, "V01", "App", "command is an empty list", "command", lambda d: d.update(command=[]))
    add(6, "V01", "App", "env name starts with a digit", "env", lambda d: d.update(env={"1X": "v"}))
    add(7, "V01", "App", "files path is not absolute", "files", lambda d: d.update(files={"etc/x": "v"}))
    add(8, "V01", "App", "reserved_cpu not a multiple of 0.001", "reserved_cpu", lambda d: d.update(reserved_cpu=0.0005))
    add(9, "V01", "App", "max_cpu below reserved_cpu", "max_cpu", lambda d: d.update(reserved_cpu=0.25, max_cpu=0.1))
    add(10, "V01", "App", "reserved_memory below 6Mi", "reserved_memory", lambda d: d.update(reserved_memory=1 * MiB))
    add(11, "V01", "App", "max_memory below reserved_memory", "max_memory",
        lambda d: d.update(reserved_memory=16 * MiB, max_memory=8 * MiB))
    add(12, "V01", "App", "label key with an upper-case letter", "labels", lambda d: d.update(labels={"Bad": "v"}))
    add(13, "V01", "App", "label value of 256 characters", "labels", lambda d: d.update(labels={"k": "v" * 256}))
    add(14, "V01", "App", "connects_to names the app itself", "connects_to", lambda d: d.update(connects_to=[d["id"]]))
    add(15, "V01", "App", "port above 65535", "port", lambda d: d.update(port=65536))
    add(16, "V01", "App", "health without a leading slash", "health", lambda d: d.update(health="healthz"))
    # Route
    add(17, "V04", "Route", "route domain with a scheme", "routes[0].domain",
        lambda d: d["routes"][0].update(domain="https://a.example.com"))
    add(18, "V04", "Route", "route domain with a wildcard", "routes[0].domain",
        lambda d: d["routes"][0].update(domain="*.example.com"))
    add(19, "V04", "Route", "route path with a trailing slash", "routes[0].path",
        lambda d: d["routes"][0].update(path="/a/"))
    add(20, "V04", "Route", "route https is not a bool or internal", "routes[0].https",
        lambda d: d["routes"][0].update(https="yes"))
    add(21, "V04", "Route", "two routes with one (domain, path)", "routes[1]",
        lambda d: d["routes"].append(dict(d["routes"][0])))
    # Volume
    add(22, "V06", "Volume", "volume key with a .. segment", "volumes",
        lambda d: d["volumes"].update({"/a/../b": d["volumes"].pop("/data")}))
    add(23, "V06", "Volume", "volume type not known", 'volumes["/data"].type',
        lambda d: d["volumes"]["/data"].update(type="ssd"))
    add(24, "V06", "Volume", "local volume without size", 'volumes["/cache"].size',
        lambda d: d["volumes"]["/cache"].pop("size"))
    add(25, "V06", "Volume", "two volumes with one name", 'volumes["/cache"].name',
        lambda d: d["volumes"]["/cache"].update(name="data"))
    # Autoscale and Metric
    add(26, "V01", "Autoscale", "scale is negative", "scale", lambda d: d.update(scale=-1))
    add(27, "V01", "Autoscale", "scale is a bool", "scale", lambda d: d.update(scale=True))
    add(28, "V01", "Autoscale", "Autoscale min above max", "scale.min", lambda d: d.update(scale={"min": 3, "max": 2}))
    add(29, "V01", "Autoscale", "Autoscale min 0 with no route and no external total rule", "scale.min",
        lambda d: d.update(scale={"min": 0, "max": 2}))
    add(30, "V01", "Metric", "cpu metric target 0", "scale.rules[0].target",
        lambda d: d.update(scale={"min": 1, "max": 2, "rules": [{"type": "cpu", "target": 0}]}))
    add(31, "V01", "Metric", "custom metric name with a hyphen", "scale.rules[0].name",
        lambda d: d.update(scale={"min": 1, "max": 2, "rules": [
            {"type": "custom", "name": "queue-depth", "target": 5, "aggregation": "total", "source": "external",
             "max_age": 60000}]}))
    # Secret reference
    add(32, "V07", "Secret", "Secret name that is not a DNS label", 'env["TOKEN"]',
        lambda d: d["env"].update(TOKEN={"secret": "Bad_Name"}))
    # PrivateImage and Login
    add(33, "V01", "Login", "registry password given as a literal", "image.credentials.password",
        lambda d: d.update(image={"ref": image, "credentials": {"type": "login", "username": "u",
                                                                 "password": "not-a-reference"}}))
    # Job (Cron and Handler of 1.1)
    add(34, "V15", "Job", "schedule interval below 1m", "schedule", lambda d: d.update(schedule="30s"))
    add(35, "V15", "Job", "timezone with an interval schedule", "timezone",
        lambda d: d.update(schedule="5m", timezone="Europe/Madrid"))
    add(36, "V15", "Job", "timeout is 0", "timeout", lambda d: d.update(timeout=0))
    add(37, "V17", "Job", "event pattern with an unknown prefix", "on[0]", lambda d: d.update(on=["nope.*"]))
    # Webhook
    add(38, "V18", "Webhook", "url is not https", "url", lambda d: d.update(url="http://hook.example.test/p6"))
    add(39, "V18", "Webhook", "secret is a plain string", "secret", lambda d: d.update(secret="plain"))
    add(40, "V18", "Webhook", "events list is empty", "events", lambda d: d.update(events=[]))
    out = []
    for n, base, klass, rule, defect, edit in rows:
        b = by[base]
        twin = copy.deepcopy(b["doc"])
        twin["id"] = self_id(n)
        doc = copy.deepcopy(twin)
        edit(doc)
        out.append({"id": f"I{n:02d}", "valid": False, "kind": b["kind"], "doc": doc, "rule": rule, "klass": klass,
                    "base": base, "defect": defect, "twin": twin})
    return out


def build(image, secret):
    valid = _valid(image, secret)
    invalid = _invalid(valid, image, secret)
    cases = valid + invalid
    assert len(valid) == 20 and len(invalid) == 40 and len(cases) == 60, (len(valid), len(invalid))
    assert len({c["rule"] for c in invalid}) == 40, "the 40 defects are of 40 different kinds"
    assert len({c["doc"]["id"] for c in cases}) == 60, "60 distinct ids"
    kinds = {k: sum(1 for c in valid if c["kind"] == k) for k in ("app", "job", "webhook")}
    assert kinds == {"app": 16, "job": 3, "webhook": 1}, kinds
    return cases
