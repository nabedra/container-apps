#!/usr/bin/env python3
"""PYCOR-029, scripted part: Event.from_env() and Cluster.from_env() in 8 scripted environments.

    python3 check_scripted.py --out DIR            # the SDK of this clone (or $NCA_SDK_SRC)
    NCA_SDK_SRC=/tmp/copy/src python3 check_scripted.py --out DIR     # the negative control: same check, patched copy

The parent starts a scripted HTTPS endpoint (shared/endpoint.py, test CA) and, for each of the 8 environments, a fresh
interpreter (`python3 -I -B check_scripted.py --child`, under strace) whose environment is exactly the case's variables plus
decoys. The child imports the package, replaces os.environ's table with a recorder, installs an audit hook, then calls
Event.from_env() and Cluster.from_env() each inside a window delimited by two marker system calls (stat of a path that does not
exist). The child prints what it saw as JSON, with every key and marker replaced by a label; the parent judges (see
EXPECTATIONS.txt, fixed before the run). No key is printed or stored: the keys are throwaway test keys, and the output carries
only booleans and counts about them.

Then, in the parent: Cluster.from_env() against Cluster(endpoint, api_key=key) on the scripted endpoint, and Event.from_env()
against the Event that cluster.watch() yields from the same JSON.
Exit 0 when every expectation holds.
"""
import argparse
import base64
import collections
import datetime
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))

EVENT_FIELDS = ("id", "cursor", "type", "timestamp", "cluster_id", "app_id", "machine_id", "data", "job_id", "run_id")
FORBIDDEN = re.compile(r"^(open|socket\..*|os\..*|subprocess\..*|ctypes\..*|glob\..*|shutil\..*|tempfile\..*|urllib\..*|http\..*|ftplib\..*|smtplib\..*|pty\..*)$")
DECOYS = {"NCA_URL": "https://decoy.invalid:1", "NCA_TOKEN": "decoy-token", "NCA_API_KEY_FILE": "/nonexistent/key",
          "NCA_CONTEXT": "decoy", "HTTPS_PROXY": "http://127.0.0.1:9", "SSL_CERT_FILE": "/nonexistent/ca.pem"}


# ================================================================ child
def child() -> None:
    spec = json.loads(sys.stdin.read())
    sys.path.insert(0, spec["src"])
    import nabedra_container_apps as nca  # imported before any window: opening the package's files is not the call's doing
    from nabedra_container_apps import Cluster, Event, ValidationError

    markers = spec["markers"]  # label -> text; never printed
    before = dict(os.environ)

    log: list = []

    class Rec(dict):
        def _l(self, kind, key=None):
            log.append((kind, key.decode("utf-8", "replace") if isinstance(key, bytes) else key))

        def __getitem__(self, k): self._l("get", k); return super().__getitem__(k)
        def get(self, k, d=None): self._l("get", k); return super().get(k, d)
        def __contains__(self, k): self._l("contains", k); return super().__contains__(k)
        def __iter__(self): self._l("iter"); return super().__iter__()
        def keys(self): self._l("keys"); return super().keys()
        def values(self): self._l("values"); return super().values()
        def items(self): self._l("items"); return super().items()
        def __len__(self): self._l("len"); return super().__len__()
        def copy(self): self._l("copy"); return super().copy()
        def __setitem__(self, k, v): self._l("set", k); super().__setitem__(k, v)
        def __delitem__(self, k): self._l("del", k); super().__delitem__(k)
        def pop(self, *a): self._l("pop", a[0] if a else None); return super().pop(*a)
        def setdefault(self, k, d=None): self._l("set", k); return super().setdefault(k, d)
        def update(self, *a, **kw): self._l("update"); super().update(*a, **kw)
        def clear(self): self._l("clear"); super().clear()
        def popitem(self): self._l("popitem"); return super().popitem()

    os.environ._data = Rec(os.environ._data)
    os.environb._data = os.environ._data

    events: list = []
    armed = [False]

    def hook(name, args):
        if armed[0]:
            events.append((name, str(args[0]) if name == "open" and args else ""))

    sys.addaudithook(hook)

    def marker(text):
        try:
            os.stat("/PYCOR029-" + text)
        except OSError:
            pass

    def bites():
        """Shows that the recorder logs a lookup, a membership test, an iteration, a length and a copy of decoy names."""
        log.clear()
        os.environ.get("DECOY_PROBE_A")
        os.getenv("DECOY_PROBE_B")
        "DECOY_PROBE_C" in os.environ
        list(os.environ)
        len(os.environ)
        os.environ.copy()
        kinds = {k for k, _ in log}
        names = {n for k, n in log if n}
        log.clear()
        return {"kinds": sorted(kinds), "ok": {"get", "iter", "len"} <= kinds and {"DECOY_PROBE_A", "DECOY_PROBE_B", "DECOY_PROBE_C"} <= names}

    def scrub(text):
        for label, value in markers.items():
            if value and value in text:
                text = text.replace(value, f"<{label}>")
        return text

    def leaks(texts):
        return sorted(label for label, value in markers.items() if value and any(value in t for t in texts))

    def run_window(label, fn):
        bite = bites()
        events.clear()
        marker(f"BEGIN-{label}")
        armed[0] = True
        try:
            result, exc = fn(), None
        except BaseException as error:  # noqa: BLE001
            result, exc = None, error
        armed[0] = False
        marker(f"END-{label}")
        names = collections.Counter(n for n, _ in events)
        record = {
            "recorder_bites": bite,
            "log": [list(item) for item in log],
            "names_read": sorted({n for k, n in log if k in ("get", "contains") and n}),
            "other_log_kinds": sorted({k for k, _ in log if k not in ("get", "contains")}),
            "events": dict(names),
            "socket_events": sum(c for n, c in names.items() if n.startswith("socket.")),
            "open_events": [p for n, p in events if n == "open"],
            "forbidden_events": sorted(n for n in names if FORBIDDEN.match(n)),
        }
        log.clear()
        if exc is not None:
            chain, seen, e = [], set(), exc
            while e is not None and id(e) not in seen:
                seen.add(id(e))
                chain.append(e)
                e = e.__cause__ or e.__context__
            texts = [t for e in chain for t in (str(e), repr(e), repr(vars(e)), repr(e.args))]
            texts.append("".join(traceback.format_exception(exc)))
            record.update(
                outcome="raised",
                exact_validation_error=type(exc) is ValidationError,
                type=f"{type(exc).__module__}.{type(exc).__qualname__}",
                path=getattr(exc, "path", None),
                message=scrub(str(exc)),
                chain=[type(e).__name__ for e in chain],
                leaks=leaks(texts),
            )
        else:
            texts = [repr(result), repr(vars(result))]
            if isinstance(result, Cluster):
                tr = result._transport
                texts += [repr(tr), repr(vars(tr)), repr(tr._key), repr(tr._key._key)]
                texts += [repr(getattr(result, n)) for n in ("apps", "machines", "machine_scale", "secrets", "certificates", "volumes",
                                                            "jobs", "tokens", "usage", "prices", "webhooks")]
                record.update(endpoint=result.endpoint, cluster_id=result._transport.cluster_id, timeout=result._transport.timeout,
                              attributes=sorted(vars(result)))
            else:
                import dataclasses
                fields = {}
                for name in ("id", "cursor", "type", "timestamp", "cluster_id", "app_id", "machine_id", "data", "job_id", "run_id"):
                    value = getattr(result, name)
                    fields[name] = value.isoformat() if isinstance(value, datetime.datetime) else value
                record.update(fields=fields, tz_offset_s=result.timestamp.utcoffset().total_seconds(),
                              is_event=isinstance(result, Event), dataclass_fields=[f.name for f in dataclasses.fields(result)])
            record.update(outcome="ok", leaks=leaks(texts))
        if isinstance(result, Cluster):
            result.close()
        return record

    out = {"python": sys.version.split()[0], "event": run_window("event", Event.from_env), "cluster": run_window("cluster", Cluster.from_env)}
    out["env_writes"] = [item for item in log if item[0] in ("set", "del", "pop", "update", "clear", "popitem")]
    out["env_unchanged"] = dict(os.environ) == before
    out["recorder_events_after"] = len(log)
    sys.stdout.write("RESULT " + json.dumps(out) + "\n")


# ================================================================ parent
def b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out")
    ap.add_argument("--child", action="store_true")
    args = ap.parse_args()
    if args.child:
        child()
        return 0
    if not args.out:
        ap.error("--out is required")

    import endpoint as epmod
    from endpoint import Endpoint, ok, stream

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    src = os.environ.get("NCA_SDK_SRC") or str(epmod.ROOT / "sdk" / "python" / "src")
    nca = epmod.use_sdk()
    results, failures = [], []

    def expect(name, condition, **data):
        results.append({"check": name, "ok": bool(condition), **data})
        print(f"{'ok  ' if condition else 'FAIL'} {name}" + (f"  {json.dumps(data, default=str)}" if data and not condition else ""), flush=True)
        if not condition:
            failures.append(name)

    header = {"python": sys.version.split()[0], "sdk_src": src, "load": open("/proc/loadavg").read().strip(), "uptime_start": subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()}
    print(json.dumps(header), flush=True)

    # static: the package reads the environment in exactly two places
    uses = collections.Counter()
    for path in sorted(Path(src, "nabedra_container_apps").glob("*.py")):
        text = path.read_text(encoding="utf-8")
        for needle in ("os.environ", "getenv", "environb", "putenv", "unsetenv"):
            uses[needle] += text.count(needle) if needle != "os.environ" else len(re.findall(r"os\.environ\b", text))
        if re.search(r"os\.environ\b", text):
            print(f"  environ used in {path.name}: {[l.strip() for l in text.splitlines() if re.search(r'os[.]environ', l)]}")
    expect("static: os.environ appears twice in the package (cluster.py, events.py), no getenv, environb, putenv, unsetenv",
           uses["os.environ"] == 2 and uses["getenv"] == 0 and uses["environb"] == 0 and uses["putenv"] == 0 and uses["unsetenv"] == 0, uses=dict(uses))

    with Endpoint() as ep:
        key = ep.api_key
        key_parts = key.split(".")
        key_markers = {"key": key, "key_meta": key_parts[1], "key_secret": key_parts[2]}
        home = tempfile.mkdtemp(prefix="pycor029-home-")
        for rel in (".netrc", ".config/nca/contexts.json", ".nca/contexts.json", ".config/nca/config.json"):
            p = Path(home, rel)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("bait\n")
        ts_ms = 1765900123456
        event_wire = {"id": 42, "cursor": 42, "type": "app.created", "timestamp": ts_ms, "cluster_id": ep.cluster_id,
                      "app_id": "web", "machine_id": None, "data": {"app_id": "web", "revision": 7, "nested": {"a": [1, 2, {"b": None}]}}}
        event_json = json.dumps(event_wire, separators=(",", ":"))
        tag = hashlib.sha256(os.urandom(8)).hexdigest()[:10]
        em_array, em_bad = f"EVENTMARK-{tag}-array", f"EVENTMARK-{tag}-bad"
        bad_meta = {"version": 1, "cluster_id": f"MALFMETA-{tag}", "token_id": "t1", "ca_certificate": f"not-a-cert-{tag}"}
        bad_meta_part = b64url(json.dumps(bad_meta).encode())
        bad_secret_part = b64url(os.urandom(24))
        bad_key = f"nca_v1.{bad_meta_part}.{bad_secret_part}"
        bad_markers = {"bad_key": bad_key, "bad_key_meta": bad_meta_part, "bad_key_secret": bad_secret_part,
                       "bad_cluster_id": f"MALFMETA-{tag}", "bad_ca": f"not-a-cert-{tag}"}

        base = {"NCA_EVENT": event_json, "NCA_ENDPOINT": ep.url, "NCA_API_KEY": key}
        cases = [
            # name, env changes, markers, expected event outcome, expected cluster outcome
            ("1 all set", {}, key_markers, ("ok", None), ("ok", None)),
            ("2 NCA_EVENT missing", {"NCA_EVENT": None}, key_markers, ("raised", "NCA_EVENT"), ("ok", None)),
            ("3 NCA_ENDPOINT missing", {"NCA_ENDPOINT": None}, key_markers, ("ok", None), ("raised", "NCA_ENDPOINT")),
            ("4 NCA_API_KEY missing", {"NCA_API_KEY": None}, key_markers, ("ok", None), ("raised", "NCA_API_KEY")),
            ("5 NCA_EVENT empty", {"NCA_EVENT": ""}, key_markers, ("raised", "NCA_EVENT"), ("ok", None)),
            ("6 NCA_EVENT a JSON array", {"NCA_EVENT": json.dumps([em_array, 1])}, {**key_markers, "event_array": em_array}, ("raised", "NCA_EVENT"), ("ok", None)),
            ("7 NCA_EVENT invalid JSON", {"NCA_EVENT": '{"id": 1, "type": "' + em_bad + '"'}, {**key_markers, "event_bad": em_bad}, ("raised", "NCA_EVENT"), ("ok", None)),
            ("8 NCA_API_KEY malformed", {"NCA_API_KEY": bad_key}, bad_markers, ("ok", None), ("raised", "api_key")),
        ]
        expected_names = {"event": {"NCA_EVENT"}, "cluster": {"NCA_ENDPOINT", "NCA_API_KEY"}}
        strace = subprocess.run(["which", "strace"], capture_output=True, text=True).stdout.strip()
        expect("strace is available", bool(strace))
        for name, change, markers, want_event, want_cluster in cases:
            env = {**base, **change, **DECOYS, "HOME": home}
            env = {k: v for k, v in env.items() if v is not None}
            trace = out / f"strace-{name.split()[0]}.txt"
            ep_before = (len(ep.log), len(ep.failed))
            spec = {"src": src, "markers": markers}
            proc = subprocess.run([strace, "-f", "-o", str(trace), "-e", "trace=%file,%network,%process,%ipc", sys.executable, "-I", "-B", __file__, "--child"],
                                  input=json.dumps(spec), env=env, capture_output=True, text=True, timeout=120)
            line = next((l for l in proc.stdout.splitlines() if l.startswith("RESULT ")), None)
            if line is None:
                expect(f"[{name}] child ran", False, rc=proc.returncode, stderr=proc.stderr[-300:])
                continue
            got = json.loads(line[7:])
            (out / f"case-{name.split()[0]}.json").write_text(json.dumps({"case": name, "env_names": sorted(env), "result": got}, indent=1, sort_keys=True))
            for call, want in (("event", want_event), ("cluster", want_cluster)):
                r = got[call]
                tag_ = f"[{name}] {call}"
                kind, path = want
                expect(f"{tag_}: outcome is {kind}", r["outcome"] == kind, got=r["outcome"], type=r.get("type"), message=r.get("message"))
                if kind == "raised":
                    expect(f"{tag_}: exactly ValidationError, path {path}", r.get("exact_validation_error") and r.get("path") == path, type=r.get("type"), path=r.get("path"))
                    expect(f"{tag_}: the message names {path}", path in r.get("message", ""), message=r.get("message"))
                expect(f"{tag_}: key, its parts and markers absent from message, repr, vars, traceback and chain", r["leaks"] == [], leaks=r["leaks"])
                expect(f"{tag_}: 0 socket events", r["socket_events"] == 0, events=r["events"])
                expect(f"{tag_}: 0 open events", r["open_events"] == [], opened=r["open_events"])
                expect(f"{tag_}: no event of a file, process, network or OS family", r["forbidden_events"] == [], forbidden=r["forbidden_events"], events=r["events"])
                expect(f"{tag_}: the recorder bit before the call", r["recorder_bites"]["ok"], bites=r["recorder_bites"])
                read = set(r["names_read"])
                allowed = expected_names[call] if not (call == "cluster" and path == "NCA_ENDPOINT") else {"NCA_ENDPOINT"}
                expect(f"{tag_}: variables read are {sorted(allowed)}", read == allowed, read=sorted(read))
                expect(f"{tag_}: no iteration, copy, length, write or delete of the environment", r["other_log_kinds"] == [], kinds=r["other_log_kinds"])
            expect(f"[{name}] os.environ unchanged, 0 writes", got["env_unchanged"] and got["env_writes"] == [], writes=got["env_writes"])
            if got["event"]["outcome"] == "ok":
                e = got["event"]
                want_ts = (datetime.datetime(1970, 1, 1, tzinfo=datetime.timezone.utc) + datetime.timedelta(milliseconds=ts_ms)).isoformat()
                expect(f"[{name}] event fields equal the JSON's, field by field",
                       e["fields"] == {"id": 42, "cursor": 42, "type": "app.created", "timestamp": want_ts, "cluster_id": ep.cluster_id, "app_id": "web",
                                       "machine_id": None, "data": event_wire["data"], "job_id": None, "run_id": None} and e["tz_offset_s"] == 0 and e["is_event"],
                       got=e["fields"])
            if got["cluster"]["outcome"] == "ok":
                c = got["cluster"]
                expect(f"[{name}] cluster endpoint, cluster id match", c["endpoint"] == ep.url and c["cluster_id"] == ep.cluster_id, endpoint=c["endpoint"])
            # strace: nothing between the markers of a call
            lines = trace.read_text(errors="replace").splitlines() if trace.exists() else []
            for call in ("event", "cluster"):
                b = [i for i, l in enumerate(lines) if f"/PYCOR029-BEGIN-{call}" in l]
                e_ = [i for i, l in enumerate(lines) if f"/PYCOR029-END-{call}" in l]
                if len(b) == 1 and len(e_) == 1:
                    between = lines[b[0] + 1:e_[0]]
                    expect(f"[{name}] {call}: 0 system calls of file, network, process, ipc families between the strace markers", between == [], between=between[:5])
                else:
                    expect(f"[{name}] {call}: strace markers found once each", False, begin=len(b), end=len(e_))
            after = (len(ep.log), len(ep.failed))
            expect(f"[{name}] the scripted endpoint saw 0 requests and 0 connections", after == ep_before, before=ep_before, after=after)

        # ---------------------------------------------------------------- Cluster.from_env() is Cluster(endpoint, api_key=key)
        status = {"id": ep.cluster_id, "name": "pycor029", "revision": 3, "leader_id": None, "voter_ids": [],
                  "quorum_available": True, "machine_count": 0, "app_count": 0, "pod_count": 0}
        ep.clear()
        ep.on("GET", "/v3/cluster/status", ok(status))
        saved = {k: os.environ.get(k) for k in ("NCA_ENDPOINT", "NCA_API_KEY", "NCA_EVENT")}
        try:
            os.environ.update({"NCA_ENDPOINT": ep.url, "NCA_API_KEY": key})
            via_env = nca.Cluster.from_env()
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        direct = nca.Cluster(ep.url, api_key=key)
        tr_a, tr_b = via_env._transport, direct._transport
        expect("from_env == constructor: type, endpoint, key cluster id, timeout, attribute names",
               type(via_env) is type(direct) and via_env.endpoint == direct.endpoint == ep.url and tr_a.cluster_id == tr_b.cluster_id == ep.cluster_id
               and tr_a.timeout == tr_b.timeout == 30.0 and sorted(vars(via_env)) == sorted(vars(direct))
               and tr_a._key.token_id == tr_b._key.token_id and tr_a._key.ca_certificate == tr_b._key.ca_certificate
               and tr_a._key.bearer() == tr_b._key.bearer(), timeouts=(tr_a.timeout, tr_b.timeout))
        a = via_env.status()
        n1 = len(ep.log)
        b = direct.status()
        reqs_a, reqs_b = ep.log[:n1], ep.log[n1:]
        strip = lambda r: (r.method, r.target, r.query, [(k, v) for k, v in r.headers if k.lower() not in ("x-request-id", "idempotency-key")], r.body)
        expect("from_env == constructor: GET /v3/cluster/status gives equal answers", a == b and a.id == ep.cluster_id and a.revision == 3)
        expect("from_env == constructor: the same requests (handshake and call; every header but the ids; bearer equals the key)",
               [strip(r) for r in reqs_a] == [strip(r) for r in reqs_b] and len(reqs_a) == 2 and all(r.header("Authorization") == f"Bearer {key}" for r in reqs_a + reqs_b),
               requests=[(r.method, r.target) for r in reqs_a])
        via_env.close()
        direct.close()

        # ---------------------------------------------------------------- Event.from_env() is the Event of cluster.watch()
        ep.clear()
        ep.on("GET", "/v3/events", stream([event_json], end=True))
        with nca.Cluster(ep.url, api_key=key) as cl:
            watch = cl.watch(cursor=0)
            watched = next(iter(watch))
            watch.close()
        os.environ["NCA_EVENT"] = event_json
        try:
            from_env = nca.Event.from_env()
        finally:
            os.environ.pop("NCA_EVENT", None) if saved["NCA_EVENT"] is None else os.environ.__setitem__("NCA_EVENT", saved["NCA_EVENT"])
        import dataclasses
        expect("Event.from_env() == the event cluster.watch() yields from the same JSON, all 10 fields",
               from_env == watched and all(getattr(from_env, f) == getattr(watched, f) for f in EVENT_FIELDS) and len(dataclasses.fields(from_env)) == 10,
               differing=[f for f in EVENT_FIELDS if getattr(from_env, f) != getattr(watched, f)])

    footer = {"failures": failures, "checks": len(results), "uptime_end": subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()}
    print(json.dumps(footer), flush=True)
    (out / "results.json").write_text(json.dumps({"header": header, "footer": footer, "results": results}, indent=1, default=str))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
