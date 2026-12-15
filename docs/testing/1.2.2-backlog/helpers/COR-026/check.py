#!/usr/bin/env python3
"""COR-026: every `nca` command exits 0 on success, 1 on failure, 2 on a parser rejection.

Runs 25 failing and 25 succeeding invocations, each without and with --json (100 runs), plus a
few extra runs for `nca logs`, against a live cluster. The `nca` binary runs on the WSL host
with its own HOME (contexts), so the exit status is the one of a real remote CLI. For every
invocation that reaches the API, the same request is sent with curl first and the API's own
status and error code are compared with what the CLI reported.

Environment: NCA_ADMIN_KEY (admin API key, never logged), NCA_ENDPOINT (https://host:7400 of one
machine), NCA_REGISTRY_IMAGE (a busybox image the machines can pull).
Usage: check.py --bin PATH --out DIR [--oracles-only]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import uuid

KEY_RE = re.compile(r"nca_v1\.[A-Za-z0-9_.=\-]+")
ERR_RE = re.compile(r"^error: ([a-z_]+): .+$")


def redact(s: str) -> str:
    return KEY_RE.sub("nca_v1.REDACTED", s)


class Env:
    def __init__(self, nca: str, workdir: str):
        self.nca = nca
        self.work = workdir
        self.home = os.path.join(workdir, "home")
        self.tmp = os.path.join(workdir, "tmp")
        os.makedirs(self.home)
        os.makedirs(self.tmp)
        self.admin = os.environ["NCA_ADMIN_KEY"]
        self.endpoint = os.environ["NCA_ENDPOINT"].rstrip("/")
        self.image = os.environ["NCA_REGISTRY_IMAGE"]
        self.keys = {"admin": self.admin}

    def run(self, argv, stdin=None, path=None, timeout=90):
        env = {"HOME": self.home, "TMPDIR": self.tmp, "TEMP": self.tmp, "TMP": self.tmp,
               "PATH": path if path is not None else os.environ["PATH"], "LANG": "C.UTF-8"}
        t = time.monotonic()
        p = subprocess.run([self.nca, *argv], input=stdin, capture_output=True, env=env,
                           timeout=timeout, cwd=self.work)
        return (p.returncode, p.stdout.decode(errors="replace"), p.stderr.decode(errors="replace"),
                round(time.monotonic() - t, 3))

    def api(self, method, path, body=None, key="admin", headers=None, base=None):
        """The same request with curl. Returns (status, error code or None, body text)."""
        hdr = os.path.join(self.work, "curl-headers")
        with open(hdr, "w") as f:
            f.write(f"Authorization: Bearer {self.keys[key]}\nContent-Type: application/json\n")
            if method != "GET":
                f.write(f"Idempotency-Key: cor026-{uuid.uuid4()}\n")
            for k, v in (headers or {}).items():
                f.write(f"{k}: {v}\n")
        os.chmod(hdr, 0o600)
        out = os.path.join(self.work, "curl-body")
        cmd = ["curl", "-sk", "-X", method, "-H", f"@{hdr}", "-o", out, "-w", "%{http_code}",
               "--max-time", "60", (base or self.endpoint) + path]
        if body is not None:
            cmd += ["-d", json.dumps(body)]
        status = int(subprocess.run(cmd, capture_output=True, text=True).stdout or 0)
        text = open(out, errors="replace").read() if os.path.exists(out) else ""
        code = None
        if status >= 400:
            try:
                code = json.loads(text)["error"]["code"]
            except (ValueError, KeyError, TypeError):
                code = None
        return status, code, text


def deploy_body(env, apps=("cor026-web",), jobs=("cor026-job",), **extra):
    res = [{"kind": "app", "spec": {"id": a, "image": env.image, "command": ["sleep", "3600"]}} for a in apps]
    res += [{"kind": "job", "spec": {"id": j, "image": env.image, "command": ["true"]}} for j in jobs]
    return {"resources": res, **extra}


def build_cases(env):
    W = env.work
    good = os.path.join(W, "good.json")
    upper = os.path.join(W, "upper.json")
    notjson = os.path.join(W, "notjson.txt")
    locked = os.path.join(W, "locked.json")
    missing = os.path.join(W, "does-not-exist.json")
    with open(good, "w") as f:
        json.dump(deploy_body(env), f)
    with open(upper, "w") as f:
        json.dump(deploy_body(env, apps=("Web",), jobs=()), f)
    with open(notjson, "w") as f:
        f.write("this is { not json\n")
    with open(locked, "w") as f:
        json.dump(deploy_body(env), f)
    os.chmod(locked, 0)
    dry = lambda b: dict(b, dry_run=True)  # noqa: E731
    ep2 = env.endpoint.replace(".11:", ".12:")
    S = []  # succeeding
    F = []  # failing

    def s(name, argv, oracle=None, stdin=None, effect=None, note=""):
        S.append(dict(group="success", name=name, argv=argv, exp=0, oracle=oracle, stdin=stdin,
                      effect=effect, note=note))

    def f(name, argv, exp, oracle=None, stdin=None, rejected_write=False, note="", path=None):
        F.append(dict(group="failure", name=name, argv=argv, exp=exp, oracle=oracle, stdin=stdin,
                      rejected_write=rejected_write, note=note, path=path))

    G = lambda p, key="admin": dict(method="GET", path=p, key=key)  # noqa: E731
    s("version", ["version"])
    s("context list", ["context", "list"])
    s("context use", ["context", "use", "c1"])
    s("context add (key on stdin)", ["context", "add", "c2", "--endpoint", ep2, "--api-key-stdin"],
      stdin=(env.admin + "\n").encode())
    s("cluster status", ["cluster", "status"], G("/v3/cluster/status"))
    s("cluster backup", ["cluster", "backup"], G("/v3/backup"))
    s("machines --state active", ["machines", "--state", "active"], G("/v3/machines?state=active"))
    s("machine get", ["machine", "get", "0000000000000001"], G("/v3/machines/0000000000000001"))
    s("machine label (write)", ["machine", "label", "0000000000000003", "tier=cor026"],
      dict(method="POST", path="/v3/machines/0000000000000003:label", body={"labels": {"tier": "cor026"}}),
      effect=("/v3/machines/0000000000000003", lambda b, j: (j or {}).get("labels", {}).get("tier") == "cor026"))
    s("events --limit 3", ["events", "--limit", "3"], G("/v3/events?limit=3"))
    s("apps", ["apps"], G("/v3/apps"))
    s("deploy (write)", ["deploy", "-f", good],
      dict(method="POST", path="/v3/deploy", body=dry(deploy_body(env))),
      effect=("/v3/apps/cor026-web", lambda b, j: (j or {}).get("id") == "cor026-web"))
    s("deploy --dry-run", ["deploy", "-f", good, "--dry-run"],
      dict(method="POST", path="/v3/deploy", body=dry(deploy_body(env))))
    s("app get", ["app", "get", "cor026-web"], G("/v3/apps/cor026-web"))
    s("app logs --tail 5", ["app", "logs", "cor026-web", "--tail", "5"], G("/v3/apps/cor026-web/logs?tail=5"))
    s("job trigger (write)", ["job", "trigger", "cor026-job"], None,
      effect=("/v3/runs?job_id=cor026-job", lambda b, j: len((j or {}).get("items", [])) == len((b or {}).get("items", [])) + 1))
    s("job runs", ["job", "runs"], G("/v3/runs"))
    s("token create (write)", ["token", "create", "--scope", "read"], None,
      effect=("/v3/tokens", lambda b, j: len((j or {}).get("items", [])) == len((b or {}).get("items", [])) + 1))
    s("secret set (write)", ["secret", "set", "cor026-s", "--value-stdin"],
      dict(method="PUT", path="/v3/secrets/cor026-s", body={"value": "v"}), stdin=b"v",
      effect=("/v3/secrets/cor026-s", lambda b, j: (j or {}).get("name") == "cor026-s"))
    s("secret list", ["secret", "list"], G("/v3/secrets"))
    s("cert list", ["cert", "list"], G("/v3/certificates"))
    s("app remove of an absent app (write)", ["app", "remove", "nope"],
      dict(method="DELETE", path="/v3/apps/nope"))
    s("usage", ["usage", "--start", "2026-12-01", "--end", "2026-12-15"],
      G("/v3/usage?start=2026-12-01&end=2026-12-15&group_by=app_id"))
    s("job get", ["job", "get", "cor026-job"], G("/v3/jobs/cor026-job"))
    s("webhook list", ["webhook", "list"], G("/v3/webhooks"))

    f("unknown global flag", ["--bogus", "cluster", "status"], 2)
    f("unknown subcommand", ["frobnicate"], 2)
    f("missing argument", ["app", "get"], 2)
    f("missing required flag", ["deploy"], 2)
    f("invalid enum value", ["token", "create", "--scope", "bogus"], 2)
    f("missing --end", ["usage", "--start", "2026-12-01"], 2)
    f("no command", [], 2)
    f("deploy: missing file", ["deploy", "-f", missing], 1, note="no API request is made")
    f("deploy: file is not JSON", ["deploy", "-f", notjson], 1, note="no API request is made")
    f("deploy: unreadable file (mode 000)", ["deploy", "-f", locked], 1, note="no API request is made")
    f("cert add: missing file", ["cert", "add", missing], 1, note="no API request is made")
    f("costs: missing price sheet file", ["costs", "--start", "2026-12-01", "--end", "2026-12-15", "-f", missing], 1,
      note="no API request is made")
    f("local-webhook list: no local daemon", ["local-webhook", "list"], 1, note="local socket absent on the host")
    f("context whose endpoint is closed", ["cluster", "status", "--context", "dead"], 1,
      note="TCP port 7999 refuses")
    f("unknown context", ["apps", "--context", "nosuch"], 1)
    f("context use: unknown context", ["context", "use", "nosuch"], 1)
    f("costs: no price sheet deployed", ["costs", "--start", "2026-12-01", "--end", "2026-12-15"], 1,
      dict(method="POST", path="/v3/usage:costs",
           body={"start": "2026-12-01", "end": "2026-12-15", "group_by": ["app_id"], "labels": {},
                 "daily": False, "prices": None}))
    f("prices get: none deployed", ["prices", "get"], 1, G("/v3/prices"))
    f("app get: unknown app", ["app", "get", "nope"], 1, G("/v3/apps/nope"))
    f("deploy: app id with an upper-case letter (write)", ["deploy", "-f", upper], 1,
      dict(method="POST", path="/v3/deploy", body=json.load(open(upper))), rejected_write=True)
    f("deploy with a read-scope key (write)", ["deploy", "-f", good, "--context", "ro"], 1,
      dict(method="POST", path="/v3/deploy", body=json.load(open(good)), key="ro"), rejected_write=True)
    f("revoked key", ["apps", "--context", "revoked"], 1, G("/v3/apps", key="revoked"))
    f("usage: invalid date", ["usage", "--start", "2026-13-45", "--end", "2026-12-31"], 1,
      G("/v3/usage?start=2026-13-45&end=2026-12-31&group_by=app_id"))
    f("machine label: unknown machine (write)", ["machine", "label", "nope", "x=y"], 1,
      dict(method="POST", path="/v3/machines/nope:label", body={"labels": {"x": "y"}}), rejected_write=True)
    f("app remove: stale --if-version (write)", ["app", "remove", "cor026-web", "--if-version", "999"], 1,
      dict(method="DELETE", path="/v3/apps/cor026-web", headers={"If-Match": "999"}), rejected_write=True)
    assert len(S) == 25 and len(F) == 25, (len(S), len(F))
    return S, F


def setup_contexts(env, log):
    """c1 admin, ro (read-scope key), revoked (a read key revoked at once), dead (closed port)."""
    def run(argv, stdin=None):
        rc, out, err, _ = env.run(argv, stdin)
        log.append({"setup": argv, "rc": rc, "stderr": redact(err)[:200]})
        assert rc == 0, (argv, rc, redact(err))
        return out

    run(["context", "add", "c1", "--endpoint", env.endpoint, "--api-key-stdin"], (env.admin + "\n").encode())
    run(["context", "use", "c1"])
    for name in ("ro", "revoked"):
        tok = json.loads(run(["token", "create", "--scope", "read", "--json"]))
        key = tok.get("value")
        assert key, list(tok)
        env.keys[name] = key
        run(["context", "add", name, "--endpoint", env.endpoint, "--api-key-stdin"], (key + "\n").encode())
        if name == "revoked":
            run(["token", "revoke", tok["id"]])
    run(["context", "add", "dead", "--endpoint", env.endpoint.rsplit(":", 1)[0] + ":7999", "--api-key-stdin"],
        (env.admin + "\n").encode())


def stderr_form_ok(mode, err):
    """The record's literal stderr form: one `error: CODE: MESSAGE` line, or an error body with --json."""
    if mode == "plain":
        return bool(ERR_RE.match(err.rstrip("\n"))) and err.count("\n") == 1
    try:
        return isinstance(json.loads(err)["error"]["code"], str)
    except (ValueError, KeyError, TypeError):
        return False


def evaluate(case, mode, rc, out, err, oracle):
    """Return the list of disagreements with the record for one run."""
    bad = []
    exp = case["exp"]
    if exp == 0:
        if rc != 0:
            bad.append(f"exit {rc}, expected 0")
        if err != "":
            bad.append("stderr is not empty")
        return bad
    if rc != exp:
        bad.append(f"exit {rc}, expected {exp}")
    if out != "":
        bad.append("stdout is not empty on a failure")
    code = None
    if exp == 1:
        if mode == "plain":
            m = ERR_RE.match(err.rstrip("\n"))
            if not m or err.count("\n") != 1:
                bad.append("stderr is not exactly one line matching ^error: [a-z_]+: .+$")
            else:
                code = m.group(1)
        else:
            try:
                body = json.loads(err)
                code = body["error"]["code"]
                assert isinstance(body["error"]["message"], str) and isinstance(code, str)
            except (ValueError, KeyError, TypeError, AssertionError):
                bad.append("stderr does not parse as an error body with error.code and error.message")
    else:
        if "Usage" not in err and "usage" not in err:
            bad.append("stderr has no usage text")
        if not err.startswith("error:") and case["argv"]:
            bad.append("stderr does not start with `error:`")
    if oracle and exp == 1:
        if code is not None and oracle["code"] is not None and code != oracle["code"]:
            bad.append(f"code {code} differs from the API's {oracle['code']}")
        if code is None and oracle["code"] is not None and exp == 1:
            bad.append("no code to compare with the API's " + oracle["code"])
    return bad


def _msg(r):
    try:
        return json.loads(r["stderr"])["error"]["message"]
    except (ValueError, KeyError, TypeError):
        return None


def literal_form(r):
    """The record's stderr form for a failed run, from the stored record (stderr kept to 300 chars)."""
    if r["exit"] == 1:
        return not any(("exactly one line" in d or "does not parse" in d) for d in r["disagreements"])
    return stderr_form_ok(r["mode"], r["stderr"])


def summarize(runs, extras):
    fails = [r for r in runs if r["group"] == "failure"]
    succ = [r for r in runs if r["group"] == "success"]
    api = [r for r in fails if r["api_code"]]
    exits = sorted({r["exit"] for r in fails})
    return {
        "runs": len(runs), "success_runs": len(succ), "failure_runs": len(fails),
        "success_exit0_and_empty_stderr": sum(1 for r in succ if r["exit"] == 0 and r["stderr"] == ""),
        "failure_exit_histogram": {str(k): sum(1 for r in fails if r["exit"] == k) for k in exits},
        "failures_with_exit_as_expected": sum(1 for r in fails if r["exit"] == r["expected_exit"]),
        "failures_with_empty_stdout": sum(1 for r in fails if r["stdout"] == ""),
        "failures_with_literal_stderr_form_by_exit": {
            str(k): [sum(1 for r in fails if r["exit"] == k and literal_form(r)),
                     sum(1 for r in fails if r["exit"] == k)] for k in exits},
        "parser_runs_with_one_usage_line": [sum(1 for r in fails if r["exit"] == 2 and r.get("usage_lines") == 1),
                                            sum(1 for r in fails if r["exit"] == 2)],
        "parser_runs_usage_binary_names": sorted({str(r.get("usage_binary")) for r in fails if r["exit"] == 2}),
        "api_error_runs": len(api),
        "api_code_equal": sum(1 for r in api if not any(("differs" in d or "no code" in d) for d in r["disagreements"])),
        "json_message_with_request_suffix": [
            sum(1 for r in api if r["mode"] == "json" and re.search(r" \(request req_[0-9a-f]+\)\"", r["stderr"])),
            sum(1 for r in api if r["mode"] == "json")],
        "logs_passthrough_runs": len(extras),
        "disagreeing_runs": [f"{r.get('n', 'x')} {r['name']} [{r['mode']}]: " + "; ".join(r["disagreements"])
                             for r in runs + extras if r["disagreements"]],
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--bin")
    ap.add_argument("--out")
    ap.add_argument("--oracles-only", action="store_true")
    ap.add_argument("--summarize", metavar="DIR", help="print the summary of a stored runs.jsonl and exit")
    ap.add_argument("--only", help="run only the cases whose name contains this text (a diagnosis rerun)")
    a = ap.parse_args()
    if a.summarize:
        rows = [json.loads(line) for line in open(os.path.join(a.summarize, "runs.jsonl"))]
        print(json.dumps(summarize([r for r in rows if "n" in r], [r for r in rows if "n" not in r]), indent=1))
        return 0
    assert a.bin and a.out, "--bin and --out are required"
    os.makedirs(a.out, exist_ok=True)
    work = tempfile.mkdtemp(prefix="cor026-")
    env = Env(os.path.abspath(a.bin), work)  # not resolved: the usage names the binary by the name it was run as
    log: list = []
    runs: list = []
    try:
        setup_contexts(env, log)
        S, F = build_cases(env)
        cases = [c for c in S + F if not a.only or a.only in c["name"]]
        status0 = env.api("GET", "/v3/cluster/status")[2]
        if a.oracles_only:
            for c in cases:
                o = c["oracle"]
                if o:
                    st, code, _ = env.api(o["method"], o["path"], o.get("body"), o.get("key", "admin"), o.get("headers"))
                    print(f"{c['group']:8} {c['name']:50} {st} {code}")
            return 0
        n = 0
        for c in cases:
            n += 1
            o = c["oracle"]
            oracle = None
            if o:
                st, code, text = env.api(o["method"], o["path"], o.get("body"), o.get("key", "admin"), o.get("headers"))
                oracle = {"status": st, "code": code, "message": (json.loads(text)["error"]["message"]
                          if code else None) if code else None}
                want_ok = 200 <= st < 300
                oracle["class_matches_plan"] = want_ok == (c["exp"] == 0)
            rev_before = json.loads(env.api("GET", "/v3/cluster/status")[2]).get("revision")
            effect_n = 0
            for mi, mode in enumerate(("plain", "json")):
                argv = list(c["argv"])
                if mode == "json":
                    argv.append("--json")
                eff_before = None
                if c.get("effect"):
                    st0, _, t0 = env.api("GET", c["effect"][0])
                    try:
                        eff_before = json.loads(t0) if st0 == 200 else None
                    except ValueError:
                        eff_before = None
                if mi == 1 and c["name"].startswith("cluster backup"):
                    time.sleep(1.1)  # the backup file name has a one-second resolution
                rc, out, err, secs = env.run(argv, c["stdin"])
                bad = evaluate(c, mode, rc, out, err, oracle)
                if oracle and not oracle["class_matches_plan"]:
                    bad.append(f"the API answered {oracle['status']}: the planned class is wrong")
                if c.get("effect") and rc == 0:
                    path, pred = c["effect"]
                    st, _, text = env.api("GET", path)
                    try:
                        ok = st == 200 and pred(eff_before, json.loads(text))
                    except Exception:
                        ok = False
                    if not ok:
                        bad.append("the write reported success but the readback does not show it")
                if c.get("rejected_write"):
                    rev_after = json.loads(env.api("GET", "/v3/cluster/status")[2]).get("revision")
                    if rev_after != rev_before:
                        bad.append(f"a rejected write changed the revision {rev_before} -> {rev_after}")
                runs.append(dict(n=n, group=c["group"], name=c["name"], mode=mode,
                                 argv=[redact(x) if x.startswith("nca_v1") else x.replace(work, "$W") for x in argv],
                                 expected_exit=c["exp"], exit=rc, secs=secs,
                                 stdout=redact(out).replace(work, "$W")[:300],
                                 stderr=redact(err).replace(work, "$W")[:1000],
                                 usage_lines=len(re.findall(r"^Usage: ", err, re.M)),
                                 usage_binary=(re.search(r"^Usage: (\S+)", err, re.M) or [None, None])[1],
                                 api_status=oracle and oracle["status"], api_code=oracle and oracle["code"],
                                 disagreements=bad))
                log.append(runs[-1])
        if a.only:
            shutil.rmtree(work, ignore_errors=True)
            with open(os.path.join(a.out, "runs.jsonl"), "w") as fh:
                for r in runs:
                    fh.write(json.dumps(r) + "\n")
            for r in runs:
                print(r["n"], r["name"], r["mode"], "exit", r["exit"], r["disagreements"])
            return 0
        # `nca logs` passes through journalctl's status (run with a stand-in journalctl)
        shim = os.path.join(work, "shim")
        os.makedirs(shim)
        extras = []
        for code in (0, 3, 7):
            d = os.path.join(shim, f"j{code}")
            os.makedirs(d)
            p = os.path.join(d, "journalctl")
            open(p, "w").write(f"#!/bin/sh\necho 'journal line' \nexit {code}\n")
            os.chmod(p, 0o755)
            for mode in ("plain", "json"):
                rc, out, err, _ = env.run(["logs"] + (["--json"] if mode == "json" else []), path=d)
                bad = [] if rc == code else [f"exit {rc}, journalctl exited {code}"]
                extras.append(dict(name=f"logs with journalctl exiting {code}", mode=mode, expected_exit=code,
                                   exit=rc, stdout=out[:100], stderr=err[:200], disagreements=bad))
        # observation only: a followed event stream against a closed endpoint, with --json
        for mode in ("plain", "json"):
            try:
                rc, out, err, secs = env.run(["events", "--follow", "--context", "dead"] + (["--json"] if mode == "json" else []), timeout=20)
            except subprocess.TimeoutExpired:
                rc, out, err, secs = "still running after 20 s", "", "", 20
            extras.append(dict(name="events --follow with a closed endpoint (observation)", mode=mode, expected_exit=1,
                               exit=rc, stdout=out[:300], stderr=redact(err)[:1000], disagreements=[]))
        empty = os.path.join(shim, "none")
        os.makedirs(empty)
        for mode in ("plain", "json"):
            rc, out, err, _ = env.run(["logs"] + (["--json"] if mode == "json" else []), path=empty)
            bad = []
            if rc != 1:
                bad.append(f"exit {rc}, expected 1")
            if out:
                bad.append("stdout is not empty")
            extras.append(dict(name="logs with no journalctl", mode=mode, expected_exit=1, exit=rc,
                               stdout=out[:100], stderr=err[:200], disagreements=bad))
        # cleanup of what the check created
        for argv in (["app", "remove", "cor026-web"], ["job", "remove", "cor026-job"],
                     ["secret", "remove", "cor026-s"]):
            env.run(argv)
    finally:
        os.chmod(os.path.join(work, "locked.json"), 0o600) if os.path.exists(os.path.join(work, "locked.json")) else None
        shutil.rmtree(work, ignore_errors=True)
    with open(os.path.join(a.out, "runs.jsonl"), "w") as fh:
        for r in runs + extras:
            fh.write(json.dumps(r) + "\n")
    with open(os.path.join(a.out, "table.tsv"), "w") as fh:
        fh.write("n\tgroup\tmode\tcommand\texpected\texit\tapi_status\tapi_code\tstdout_bytes\tstderr (first 160)\tdisagreements\n")
        for r in runs:
            fh.write("\t".join(str(x) for x in (
                r["n"], r["group"], r["mode"], "nca " + " ".join(r["argv"]), r["expected_exit"], r["exit"],
                r["api_status"] if r["api_status"] is not None else "-", r["api_code"] or "-",
                len(r["stdout"]), r["stderr"][:160].replace("\n", "\\n"), "; ".join(r["disagreements"]) or "-")) + "\n")
        for r in extras:
            fh.write("\t".join(str(x) for x in (
                "x", "logs", r["mode"], r["name"], r["expected_exit"], r["exit"], "-", "-", len(r["stdout"]),
                r["stderr"][:160].replace("\n", "\\n"), "; ".join(r["disagreements"]) or "-")) + "\n")
    summary = summarize(runs, extras)
    json.dump(summary, open(os.path.join(a.out, "summary.json"), "w"), indent=1)
    print(json.dumps(summary, indent=1))
    return 0 if not summary["disagreeing_runs"] else 3


if __name__ == "__main__":
    sys.exit(main())
