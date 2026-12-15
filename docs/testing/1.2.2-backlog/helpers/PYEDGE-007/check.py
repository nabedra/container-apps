#!/usr/bin/env python3
"""PYEDGE-007, the scripted part: Unicode values reach the API unchanged (Python SDK, admin API v3).

    python3 check.py [--answers live-answers.json] [--out DIR]       # NCA_SDK_SRC selects the package under test

The endpoint is helpers/shared/endpoint.py (a local HTTPS server with a test-CA certificate that answers from a script and
logs every request). The SDK under test sends each value; the check decodes the LOGGED request body (bytes, as received) with
json.loads and compares the UTF-8 bytes of the decoded value with the bytes of the value that was given. Never a repr.

Sections
  A  every value of corpus.py, alone in an env entry, in a command item and (where the API accepts it) in a label value
  B  all values at once in one App and one Job
  C  the four entry sizes 131,071 / 131,072 / 131,073 / 1,048,576 bytes (name BIG, "=", value and the NUL counted).
     The endpoint answers the two larger ones with the daemon's own answers recorded live by probe.py (live-answers.json)
  D  NUL in an env value, a command item and a label value: ValidationError, 0 requests
  E  label values the API refuses (control characters, 256 characters): the SDK refuses them first, 0 requests
Exit code 0 when every row holds.
"""
import argparse
import hashlib
import json
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "shared"))
import corpus  # noqa: E402
import endpoint  # noqa: E402
from endpoint import Endpoint, ok  # noqa: E402

nca = endpoint.use_sdk()
ROOT = endpoint.ROOT
DEFAULT_ANSWERS = ROOT / "docs/testing/1.2.2-backlog/evidence/assets/PYEDGE-007/live-answers.json"
DEPLOYMENT = {"id": "dep-1", "kind": "batch", "resource_id": "edge", "app_id": "edge", "revision": 3, "action": "created",
              "changes": []}

FAILS = []
COUNTS = {}
ROWS = []


def row(section, name, good, detail=""):
    COUNTS.setdefault(section, [0, 0])[0 if good else 1] += 1
    if not good:
        FAILS.append(f"{section} {name}")
    print(f"{'ok  ' if good else 'FAIL'} {section} {name}{(': ' + detail) if detail else ''}", flush=True)


def sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def hexhead(data, n=24):
    return data[:n].hex()


class Run:
    def __init__(self, cluster, ep):
        self.cluster, self.ep = cluster, ep

    def deploy(self, build):
        """Builds a declaration and deploys it. Returns (exception or None, POST /v3/deploy requests, where it was raised)."""
        before = len(self.ep.log)
        where, error = "none", None
        try:
            where = "construction"
            resource = build()
            where = "deploy"
            self.cluster.deploy(resource)
        except Exception as exc:  # the class is reported, not hidden
            error = exc
        posts = [r for r in self.ep.log[before:] if r.method == "POST" and r.path == "/v3/deploy"]
        others = [r for r in self.ep.log[before:] if not (r.method == "POST" and r.path == "/v3/deploy")]
        return error, posts, others, where


def decoded_spec(request):
    """The spec of the first resource, decoded from the logged body bytes (strict UTF-8, then JSON)."""
    text = request.body.decode("utf-8")  # raises when the body is not UTF-8
    return json.loads(text)["resources"][0]["spec"]


def same_bytes(sent, got):
    return isinstance(got, str) and got.encode("utf-8") == sent.encode("utf-8")


def describe(sent, got):
    if not isinstance(got, str):
        return f"got {type(got).__name__} {got!r}"[:120]
    return f"sent {len(sent.encode())} bytes {hexhead(sent.encode())}, got {len(got.encode('utf-8', 'surrogatepass'))} bytes {hexhead(got.encode('utf-8', 'surrogatepass'))}"


def exact(run, section, name, build, locate, sent):
    """One request carrying ``sent``: exactly one POST, valid UTF-8 body, the decoded value equal in bytes."""
    error, posts, others, where = run.deploy(build)
    if error is not None:
        return row(section, name, False, f"raised {type(error).__name__} at {where}: {str(error)[:100]}; POSTs {len(posts)}")
    if len(posts) != 1:
        return row(section, name, False, f"{len(posts)} POST /v3/deploy requests")
    try:
        got = locate(decoded_spec(posts[0]))
    except (UnicodeDecodeError, ValueError, KeyError) as exc:
        return row(section, name, False, f"logged body not decodable: {type(exc).__name__}: {str(exc)[:80]}")
    good = same_bytes(sent, got)
    ctype = posts[0].header("Content-Type") or ""
    ROWS.append((section, name, len(sent.encode()), sha(sent), good))
    row(section, name, good and "charset=utf-8" in ctype.lower(),
        f"{len(sent.encode())} bytes, sha256 {sha(sent)}" if good else describe(sent, got))


def make_app(**kw):
    return nca.App("edge-app", image="busybox", reserved_cpu=0.1, reserved_memory="64Mi", max_memory="256Mi", **kw)


def make_job(**kw):
    return nca.Job("edge-job", image="busybox", reserved_cpu=0.1, reserved_memory="64Mi", max_memory="256Mi", **kw)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--answers", default=str(DEFAULT_ANSWERS))
    parser.add_argument("--out", default=None)
    args = parser.parse_args()
    answers = {a["entry_bytes"]: a for a in json.load(open(args.answers)) if "entry_bytes" in a}
    t0 = time.time()
    print(f"sdk under test: {nca.__file__}")
    with Endpoint(names=["cluster.example.com"]) as ep:
        cluster = nca.Cluster(ep.url, api_key=ep.api_key)
        run = Run(cluster, ep)

        # the endpoint answers every deploy with a receipt, except an entry over 131,072 bytes: then the daemon's own answer
        def deploy_answer(request):
            spec = json.loads(request.body.decode("utf-8", "replace"))["resources"][0]["spec"]
            big = (spec.get("env") or {}).get("BIG")
            if big is not None:
                size = corpus.entry_bytes("BIG", big)
                if size > corpus.LIMIT and size in answers:
                    live = answers[size]
                    return ok(live["body"], status=live["status"], headers={"X-Request-Id": live["request_id"]})
            return ok(DEPLOYMENT)

        ep.on("POST", "/v3/deploy", deploy_answer)

        # A -------------------------------------------------------------------------------------------------------
        print("== A: every value alone ==")
        for i, (key, text, classes) in enumerate(corpus.VALUES, 1):
            n, k = corpus.env_name(i), corpus.label_key(i)
            exact(run, "A", f"env {key}", lambda: make_app(env={n: text}), lambda s: s["env"][n], text)
            exact(run, "A", f"command {key}", lambda: make_app(command=["cmd", text]), lambda s: s["command"][1], text)
            if corpus.label_ok(text):
                exact(run, "A", f"label {key}", lambda: make_app(labels={k: text}), lambda s: s["labels"][k], text)

        # B -------------------------------------------------------------------------------------------------------
        print("== B: all values at once ==")
        env = {corpus.env_name(i): t for i, (_, t, _) in enumerate(corpus.VALUES, 1)}
        labels = {corpus.label_key(i): t for i, (_, t, _) in enumerate(corpus.VALUES, 1) if corpus.label_ok(t)}
        command = ["cmd"] + [t for _, t, _ in corpus.VALUES]
        for kind, make in (("App", make_app), ("Job", make_job)):
            error, posts, _, where = run.deploy(lambda: make(env=env, labels=labels, command=command))
            if error is not None or len(posts) != 1:
                row("B", kind, False, f"{type(error).__name__ if error else ''} {where}; POSTs {len(posts)}")
                continue
            try:
                spec = decoded_spec(posts[0])
            except (UnicodeDecodeError, ValueError) as exc:
                row("B", kind, False, f"logged body not decodable: {type(exc).__name__}: {str(exc)[:80]}")
                continue
            bad = [n for n, t in env.items() if not same_bytes(t, spec["env"].get(n))]
            bad += [k for k, t in labels.items() if not same_bytes(t, spec["labels"].get(k))]
            bad += [f"command[{j}]" for j, t in enumerate(command) if not same_bytes(t, spec["command"][j])]
            good = not bad and len(spec["env"]) == len(env) and len(spec["labels"]) == len(labels) and len(spec["command"]) == len(command)
            row("B", kind, good, f"{len(env)} env values, {len(labels)} label values, {len(command)} command items, request {len(posts[0].body)} bytes"
                if good else f"differ: {bad[:6]}")

        # C -------------------------------------------------------------------------------------------------------
        print("== C: the four sizes ==")
        sizes = []
        for size in corpus.SIZES:
            value = corpus.value_for_entry("BIG", size)
            error, posts, others, where = run.deploy(lambda: make_app(env={"BIG": value}))
            line = f"entry {size} bytes (value {len(value.encode())} bytes, {len(value)} characters)"
            if len(posts) != 1:
                row("C", f"{size} sent", False, f"{line}: {len(posts)} POST requests; raised {type(error).__name__ if error else None} at {where}: {str(error)[:90]}")
                sizes.append((size, "not sent", None))
                continue
            try:
                got = decoded_spec(posts[0])["env"]["BIG"]
            except (UnicodeDecodeError, ValueError, KeyError) as exc:
                row("C", f"{size} sent", False, f"{line}: logged body not decodable: {exc}")
                continue
            sent_ok = same_bytes(value, got) and corpus.entry_bytes("BIG", got) == size
            row("C", f"{size} sent", sent_ok, f"{line}: body {len(posts[0].body)} bytes, decoded value equal in bytes, sha256 {sha(value)}")
            if size <= corpus.LIMIT:
                row("C", f"{size} accepted", error is None, f"no exception ({type(error).__name__ if error else 'none'})")
                sizes.append((size, "accepted", None))
            else:
                live = answers.get(size)
                want_path = live["body"]["error"]["path"]
                want_id = live["body"]["error"]["request_id"]
                good = (type(error) is nca.errors.ValidationError and error.path == want_path and error.request_id == want_id
                        and error.status == 400 and error.code == "invalid" and len(posts) == 1)
                row("C", f"{size} refused", good,
                    f"{type(error).__name__ if error else 'no exception'}, path {getattr(error, 'path', None)!r} (want {want_path!r}), "
                    f"request id {getattr(error, 'request_id', None)} (want {want_id}), status {getattr(error, 'status', None)}, POSTs {len(posts)}")
                sizes.append((size, "refused", want_path))

        # D -------------------------------------------------------------------------------------------------------
        print("== D: NUL ==")
        nul = {"env middle": lambda: make_app(env={"A": "a\x00b"}), "env only": lambda: make_app(env={"A": "\x00"}),
               "env end": lambda: make_app(env={"A": "tail\x00"}), "command item": lambda: make_app(command=["cmd", "a\x00b"]),
               "command first item": lambda: make_app(command=["\x00"]), "label value": lambda: make_app(labels={"k": "a\x00b"}),
               "job env": lambda: make_job(env={"A": "a\x00b"}), "job command item": lambda: make_job(command=["cmd", "a\x00b"])}
        for name, build in nul.items():
            before = len(ep.log)
            error, posts, others, where = run.deploy(build)
            good = type(error) is nca.errors.ValidationError and len(ep.log) == before
            row("D", name, good, f"{type(error).__name__ if error else 'no exception'} at {where}, path {getattr(error, 'path', None)!r}, "
                f"requests {len(ep.log) - before}")

        # E -------------------------------------------------------------------------------------------------------
        print("== E: label values the API refuses ==")
        refused = {"tab": "a\tb", "newline": "a\nb", "NEL U+0085": "a\u0085b", "DEL": "a\x7fb", "ESC": "a\x1bb",
                   "256 characters": "é" * 256}
        for name, text in refused.items():
            before = len(ep.log)
            error, posts, others, where = run.deploy(lambda: make_app(labels={"edge": text}))
            good = type(error) is nca.errors.ValidationError and len(ep.log) == before
            row("E", name, good, f"{type(error).__name__ if error else 'no exception'} at {where}, path {getattr(error, 'path', None)!r}, "
                f"requests {len(ep.log) - before}")
        exact(run, "E", "label of 255 characters (accepted)", lambda: make_app(labels={"edge": "é" * 255}), lambda s: s["labels"]["edge"], "é" * 255)

        total = len([r for r in ep.log if r.path == "/v3/deploy"])
        print(f"endpoint: {len(ep.log)} requests logged, {total} POST /v3/deploy, failed connections {ep.failed_connections}")
        if args.out:
            out = Path(args.out)
            out.mkdir(parents=True, exist_ok=True)
            lines = ["key\tclasses\tbytes\tcharacters\tsha256_16\twhere tested"]
            for key, text, classes in corpus.VALUES:
                where = "env, command" + (", label" if corpus.label_ok(text) else " (label refused by the API: control character)")
                lines.append(f"{key}\t{classes}\t{len(text.encode())}\t{len(text)}\t{sha(text)}\t{where}")
            (out / "corpus.tsv").write_text("\n".join(lines) + "\n", encoding="utf-8")
            size_lines = ["entry_bytes\tvalue_bytes\tvalue_characters\toutcome\tpath"]
            for size, outcome, path in sizes:
                v = corpus.value_for_entry("BIG", size)
                size_lines.append(f"{size}\t{len(v.encode())}\t{len(v)}\t{outcome}\t{path or ''}")
            (out / "sizes.tsv").write_text("\n".join(size_lines) + "\n", encoding="utf-8")

    print("summary: " + ", ".join(f"{s} {g} ok {b} failed" for s, (g, b) in sorted(COUNTS.items())) + f"; {time.time() - t0:.1f} s")
    print("PASS" if not FAILS else f"FAIL: {len(FAILS)} rows")
    return 1 if FAILS else 0


sys.exit(main())
