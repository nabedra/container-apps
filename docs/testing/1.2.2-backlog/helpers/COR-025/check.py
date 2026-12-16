#!/usr/bin/env python3
"""COR-025: every `--json` output of `nca` is the API body.

    python3 -I check.py --bin NCA --work DIR --out DIR [--phases enumerate,reads,pages,local,streams,breaks,state]

Run on the WSL host against the live cluster that `fixtures.py` filled (LIVE_PREFIX, LIVE_SUBNET_PREFIX as for
`live`). `NCA` is the binary under test (the product, or the mutant of the negative control). Contexts live in
`DIR/home` (`c1` points at machine 1, with the admin key); the API is read with curl, the same endpoint and the same key.

==== Fixed before the run (never changed after seeing a result) ====

Equal. Two JSON values are equal when they are the same value after parsing: key order, white space and the
spelling of a number do not matter; the type of every value does (1, 1.0, true and "1" differ; null is not an
absent key).

Ignored fields. Only these, and only for the named answer. Nothing else is ignored, so a field that moves is reported:
  * `request_id` of an error body and the `X-Request-Id` header: the id of the request that produced the answer. A
    success body has none, so nothing is removed from one. (`request_id` of a volume is a different field and is compared.)
  * `last_seen` in `GET /v3/machines` and `GET /v3/machines/{id}`: the time the answering machine stamps on its own
    row (`now_ms()`), so it is the time of the answer.
  * `view_age_ms` in `GET /v3/local/status`: the age of the daemon's view of the cluster, at the answer.
The number of values removed by this list is recorded for every command.

The API body of a command. For a single object: the body of the GET (or of the POST of `usage:costs`) that the
command sends, fetched with curl at a quiet moment with the same identity (the admin key of context `c1`). For a
list: every page of that route at the default page size, put together as `{"items": all, "next_page_token": null}`
plus any other top-level field of the first page. The CLI's one document must equal that document.

Quiet moment. The route is fetched before and after the CLI runs. If the two fetches differ after the ignored
fields are removed, the answer moved while the CLI ran: the run is `moving`, is repeated once, and if it still
moves the command is reported as `moving` with the fields that moved. It is never counted as equal or as a
difference of the CLI. Newest event id and cluster revision are read at the start and at the end of each phase.

One JSON value. Standard output is exactly one JSON value: it parses as a whole, with nothing else on it (an empty
output, two values or text around one value all fail). Standard error is recorded apart and is not judged here.
Streams: every line of standard output parses as a JSON value and the output ends with a newline.

Exit. Every command of this record that has a successful outcome exits 0.

Classes. read (single object, list), stream, local (status, version, context list), state-changing. State-changing
commands run once with `--json` on disposable objects (a disposable app, job, secret, token, certificate, webhook,
volume, a worker machine) and are judged by the same two sentences: exit 0 and one JSON value; where the body is the
resource, it is also compared with a read of it afterwards.

Pages. Every list command is run twice: directly (default page size 100) and through `pageproxy.py` on a unix
socket (NCA_SOCKET, `--context local`), which adds `limit=7` (`limit=2` for machines) to every list request that
carries none, so that 23 items are read over four requests and 4 machines over two. The proxy changes nothing else.

Streams. 10 s each, then SIGINT. A broken stream: cut by the proxy in the middle of a line, and cut by stopping the
daemon of the machine the context points at.

==== Negative control ====
`apps-one-page-and-wrapped-cluster-status.patch`: `nca apps` stops after the first page, `nca cluster status
--json` prints `{"status": <body>}`. The same `--phases reads,pages,local` runs with the mutant; the checks of the
product that fail also fail there, and exactly these two commands are added to them.
"""
from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import commands as cmdset  # noqa: E402
import lib  # noqa: E402
from lib import SUBNET, parse_lines, parse_single, say, typed, scrub, diff, shape, redact  # noqa: E402

IGNORE_ALL: set = set()  # `request_id`: the id of the request is in the X-Request-Id header and in error bodies; a success body has none
IGNORE_ROUTE = [(re.compile(r"^/v3/machines(/[^/?]+)?(\?|$)"), {"last_seen"}), (re.compile(r"^/v3/local/status"), {"view_age_ms"})]
PAGE = 7
SECRET_KEYS = {"value", "api_key", "bootstrap", "token"}


def ignore_for(route: str) -> set:
    keys = set(IGNORE_ALL)
    for rx, ks in IGNORE_ROUTE:
        if rx.match(route):
            keys |= ks
    return keys


class LocalApi:
    """The same API through the unix socket of a machine, with curl inside its container."""

    def __init__(self, machine):
        self.machine = machine

    def get(self, path):
        r = subprocess.run(["docker", "exec", lib.live.container(self.machine), "curl", "-s", "--unix-socket", "/run/nca/nca.sock",
                            "-w", "\n%{http_code}", "http://localhost" + path], capture_output=True, timeout=60)
        body, _, status = r.stdout.rpartition(b"\n")
        return int(status or 0), body

    def pages(self, path, post_body=None):
        pages, token = [], None
        while True:
            q = path + ("&" if "?" in path else "?") + "page_token=" + token if token else path
            st, body = self.get(q)
            if st != 200:
                raise RuntimeError(f"{path}: {st} {body[:200]!r}")
            doc = json.loads(body)
            pages.append(doc)
            token = doc.get("next_page_token")
            if not token:
                break
        merged = {k: v for k, v in pages[0].items() if k not in ("items", "next_page_token")}
        merged["items"] = [i for p in pages for i in p.get("items", [])]
        merged["next_page_token"] = None
        return merged, pages


class Check:
    def __init__(self, a):
        self.a = a
        self.out = Path(a.out)
        self.out.mkdir(parents=True, exist_ok=True)
        self.work = Path(a.work)
        self.cli = lib.Cli(a.bin, self.work / "home")
        self.api = lib.Api(f"https://{SUBNET}.11:{lib.PORT}", self.work / "api")
        self.rows: list[dict] = []
        self.seq = 0
        self.proxies: list[subprocess.Popen] = []
        self.fx: dict = {}
        self.cli_pages = None
        self.runs_file = open(self.out / "runs.jsonl", "a")

    # ------------------------------------------------------------ plumbing
    def add(self, **kw):
        self.seq += 1
        kw["n"] = self.seq
        self.rows.append(kw)
        self.runs_file.write(json.dumps(kw, default=str) + "\n")
        self.runs_file.flush()
        return kw

    def start_proxy(self, name, **extra):
        keyfile = self.work / "api" / "key"
        keyfile.write_text(lib.live.api_key())
        os.chmod(keyfile, 0o600)
        sock = self.work / f"{name}.sock"
        log = self.out / f"proxy-{name}.jsonl"
        log.write_text("")
        cmd = [sys.executable, "-I", str(HERE / "pageproxy.py"), "--listen", str(sock), "--host", f"{SUBNET}.11",
               "--ca", str(self.work / "api" / "ca.pem"), "--key-file", str(keyfile), "--log", str(log)]
        for k, v in extra.items():
            cmd += [f"--{k.replace('_', '-')}", str(v)]
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, text=True)
        assert p.stdout.readline().strip() == "ready", "proxy did not start"
        self.proxies.append(p)
        return str(sock), log

    def stop_proxies(self):
        for p in self.proxies:
            p.terminate()
        self.proxies.clear()

    def newest_event(self):
        merged, _ = self.api.pages("/v3/events")
        return merged["items"][-1]["id"] if merged["items"] else 0

    def revision(self):
        return self.api.json("/v3/cluster/status").get("revision")

    def quiet(self, secs=20):
        """Wait until no event arrives for `secs` seconds; returns (newest event, revision)."""
        last, since = None, time.monotonic()
        deadline = time.monotonic() + 300
        while time.monotonic() - since < secs:
            n = self.newest_event()
            if n != last:
                last, since = n, time.monotonic()
            if time.monotonic() > deadline:
                raise SystemExit("the cluster is not quiet after 300 s")
            time.sleep(2)
        return last, self.revision()

    def load_fixture_ids(self):
        api, fx = self.api, self.fx
        fx["today"] = datetime.datetime.now(datetime.timezone.utc).date().isoformat()
        fx["run_id"] = api.pages("/v3/runs?job_id=runs23")[0]["items"][0]["id"]
        fx["cert_id"] = api.pages("/v3/certificates")[0]["items"][0]["id"]
        fx["volume_id"] = api.pages("/v3/volumes")[0]["items"][0]["volume_id"]
        ev = api.pages("/v3/events")[0]["items"]
        fx["cursor"] = ev[len(ev) // 2]["id"]
        fx["machines"] = [m["id"] for m in api.pages("/v3/machines")[0]["items"]]

    # ------------------------------------------------------------ the enumeration
    def phase_enumerate(self):
        res = cmdset.compare(self.a.bin, Path(self.a.doc))
        (self.out / "commands.json").write_text(json.dumps(res, indent=1))
        self.leaves = res["leaves"]
        v3 = res["V3"]
        same = v3["same_names"] and v3["same_number"]
        say(f"enumerate: {res['leaf_count']} leaf commands of `nca --help`; table 'Command line' of v3.md {v3['reference_count']}; same names {v3['same_names']}, "
            f"same number {v3['same_number']}; in the CLI only {v3['in_cli_not_in_reference']}, in the table only {v3['in_reference_not_in_cli']}")
        self.add(phase="enumerate", leaf="(all)", mode="help", exit=0, parses=None, equal="yes" if same else "no",
                 diffs=[] if same else [f"CLI only {v3['in_cli_not_in_reference']}; table only {v3['in_reference_not_in_cli']}"],
                 note=f"{res['leaf_count']} leaf commands in --help; {v3['reference_count']} in the table of v3.md ({v3['table_rows']} rows); "
                      f"for information, the 1.1.0 set of v2.md section 17 has {res['V2']['reference_count']}")
        return res

    # ------------------------------------------------------------ reads
    def reads(self):
        fx = self.fx
        d = fx["today"]
        u = f"start={d}&end={d}"
        cost_body = lambda labels, daily: {"start": d, "end": d, "group_by": ["app_id"], "labels": labels, "daily": daily, "prices": None}  # noqa: E731
        R = lambda leaf, argv, route, kind="single", **kw: dict(leaf=leaf, argv=argv, route=route, kind=kind, **kw)  # noqa: E731
        return [
            R("cluster status", ["cluster", "status"], "/v3/cluster/status"),
            R("cluster resources", ["cluster", "resources"], "/v3/cluster/resources"),
            R("machines", ["machines"], "/v3/machines", "list"),
            R("machines", ["machines", "--state", "active"], "/v3/machines?state=active", "list", variant="--state active"),
            R("machine get", ["machine", "get", fx["machines"][0]], f"/v3/machines/{fx['machines'][0]}"),
            R("apps", ["apps"], "/v3/apps", "list"),
            R("apps", ["apps", "--label", "cor025=yes"], "/v3/apps?label=cor025%3Dyes", "list", variant="--label cor025=yes"),
            R("app get", ["app", "get", "pods23"], "/v3/apps/pods23"),
            R("app status", ["app", "status", "pods23"], "/v3/apps/pods23/status"),
            R("app pods", ["app", "pods", "pods23"], "/v3/apps/pods23/pods", "list"),
            R("app history", ["app", "history", "hist23"], "/v3/apps/hist23/history", "list"),
            R("app sources", ["app", "sources", "target"], "/v3/apps/target/sources", "list"),
            R("jobs", ["jobs"], "/v3/jobs", "list"),
            R("job get", ["job", "get", "runs23"], "/v3/jobs/runs23"),
            R("job runs", ["job", "runs"], "/v3/runs", "list"),
            R("job runs", ["job", "runs", "runs23"], "/v3/runs?job_id=runs23", "list", variant="ID"),
            R("job run get", ["job", "run", "get", fx["run_id"]], f"/v3/runs/{fx['run_id']}"),
            R("token list", ["token", "list"], "/v3/tokens", "list"),
            R("secret list", ["secret", "list"], "/v3/secrets", "list"),
            R("secret get", ["secret", "get", "s01"], "/v3/secrets/s01"),
            R("cert list", ["cert", "list"], "/v3/certificates", "list"),
            R("cert get", ["cert", "get", fx["cert_id"]], f"/v3/certificates/{fx['cert_id']}"),
            R("volumes", ["volumes"], "/v3/volumes", "list"),
            R("volume get", ["volume", "get", fx["volume_id"]], f"/v3/volumes/{fx['volume_id']}"),
            R("usage", ["usage", "--start", d, "--end", d], f"/v3/usage?{u}", "list"),
            R("usage", ["usage", "--start", d, "--end", d, "--daily"], f"/v3/usage?{u}&daily=true", "list", variant="--daily"),
            R("usage", ["usage", "--start", d, "--end", d, "--label", "cor025=yes"], f"/v3/usage?{u}&label=cor025%3Dyes", "list", variant="--label"),
            R("costs", ["costs", "--start", d, "--end", d], "/v3/usage:costs", "list", post=cost_body({}, False)),
            R("costs", ["costs", "--start", d, "--end", d, "--daily", "--label", "cor025=yes"], "/v3/usage:costs", "list",
              post=cost_body({"cor025": "yes"}, True), variant="--daily --label"),
            R("prices get", ["prices", "get"], "/v3/prices"),
            R("machine-scale get", ["machine-scale", "get"], "/v3/machine-scale"),
            R("webhook list", ["webhook", "list"], "/v3/webhooks", "list"),
            R("webhook get", ["webhook", "get", "wh01"], "/v3/webhooks/wh01"),
            R("webhook deliveries", ["webhook", "deliveries", "wh01"], "/v3/webhooks/wh01/deliveries", "list"),
            R("events", ["events"], "/v3/events", "list"),
            R("events", ["events", "--limit", "3"], "/v3/events?limit=3", "page", variant="--limit 3"),
            R("events", ["events", "--types", "app.updated"], "/v3/events?types=app.updated", "list", variant="--types app.updated"),
            R("events", ["events", "--cursor", str(fx["cursor"])], f"/v3/events?cursor={fx['cursor']}", "list", variant="--cursor"),
            R("job runs", ["job", "runs", "--limit", "5"], "/v3/runs?limit=5", "page", variant="--limit 5"),
            R("job runs", ["job", "runs", "--limit", "100"], "/v3/runs?limit=100", "page", variant="--limit 100"),
        ]

    def run_read(self, spec, mode):
        cli = self.cli if mode == "direct" else self.cli_pages
        argv = list(spec["argv"]) + ["--json"] + (["--context", "local"] if mode == "pages" else [])
        route, kind = spec["route"], spec["kind"]
        post = spec.get("post")
        keys = ignore_for(route)

        def fetch():
            if kind in ("single", "page"):
                st, b = self.api.get(route)
                if st != 200:
                    raise RuntimeError(f"GET {route}: {st} {b[:200]!r}")
                return json.loads(b), 1
            merged, pages = self.api.pages(route, post)
            return merged, len(pages)

        note, tries = "", 0
        while True:
            tries += 1
            a1, n1 = fetch()
            offset = len(open(self.out / "proxy-pages.jsonl").readlines()) if mode == "pages" else 0
            r = cli.run(argv, timeout=180)
            a2, n2 = fetch()
            c1, c2 = {}, {}
            s1, s2 = scrub(a1, keys, c1), scrub(a2, keys, c2)
            moving = typed(s1) != typed(s2)
            if not moving or tries == 2:
                break
            note = "the route moved during the first try; repeated once"
        ok, val, why = parse_single(r.text)
        row = dict(phase="reads" if mode == "direct" else "pages", leaf=spec["leaf"], variant=spec.get("variant", ""), mode=mode,
                   argv=argv, exit=r.rc, secs=r.secs, stdout_bytes=len(r.out), stdout_sha=hashlib.sha256(r.out).hexdigest()[:12],
                   stderr=redact(r.etext)[:300], parses=ok, route=route, api_pages=n1, ignored=c1, note=note)
        if r.rc != 0 or not ok:
            row.update(equal="no", diffs=[f"exit {r.rc}" if r.rc != 0 else why], shape=None)
            return self.add(**row)
        row["shape"] = shape(val)
        if mode == "pages":
            lines = open(self.out / "proxy-pages.jsonl").readlines()[offset:]
            reqs = [json.loads(x) for x in lines]
            base = route.split("?")[0]
            row["cli_requests"] = [(q["path"], q.get("items"), q.get("next")) for q in reqs if q["path"].split("?")[0] == base]
        if moving:
            _, ds = None, diff(s1, s2)
            row.update(equal="moving", diffs=["the API answer moved: " + x for x in ds[:4]])
            return self.add(**row)
        cs = {}
        cli_s = scrub(val, keys, cs)
        if typed(cli_s) == typed(s1):
            row.update(equal="yes", diffs=[])
        else:
            ds = diff(cli_s, s1)
            if isinstance(val, list) and isinstance(s1, dict) and "items" in s1:
                row["items_equal"] = typed(val) == typed(s1["items"])
                ds.insert(0, f"the CLI prints a bare array of {len(val)} items; the API body is an object with items and next_page_token"
                          + (" (the items are equal)" if row["items_equal"] else " (the items differ)"))
            row.update(equal="no", diffs=ds)
        if kind == "page":
            self.limit_followup(spec, val, row, keys)
        if kind == "list" and isinstance(val, dict) and "items" in val:
            row["cli_items"] = len(val["items"])
            row["api_items"] = len(s1["items"]) if isinstance(s1, dict) and "items" in s1 else None
        if mode == "direct":
            p = cli.run(list(spec["argv"]), timeout=180)
            pok, _, _ = parse_single(p.text)
            row["plain_exit"], row["plain_is_json"] = p.rc, pok
        return self.add(**row)

    def limit_followup(self, spec, val, row, keys):
        """`--limit N`: the token is the API's (the whole body was compared), and the next page starts right after the last item
        printed. The list without a limit is read with curl; the printed items must be its first n; the page that the token names
        (same limit) must begin with the item that follows the n-th; without a token nothing may follow."""
        base, _, q = spec["route"].partition("?")
        params = [p for p in q.split("&") if p]
        limit = int(next(p[6:] for p in params if p.startswith("limit=")))
        rest = "&".join(p for p in params if not p.startswith("limit="))
        full, _ = self.api.pages(base + ("?" + rest if rest else ""))
        items, tok = val.get("items", []), val.get("next_page_token")
        n, all_ = len(items), full["items"]
        chk = {"limit": limit, "printed": n, "items_in_the_list": len(all_), "token_printed": bool(tok)}
        bad = []
        if n != min(limit, len(all_)):
            bad.append(f"{n} items printed for a limit of {limit} on a list of {len(all_)}")
        if typed(scrub(items, keys, {})) != typed(scrub(all_[:n], keys, {})):
            bad.append("the printed items are not the first items of the list")
        if tok:
            st, body = self.api.get(spec["route"] + "&page_token=" + tok)
            if st != 200:
                bad.append(f"the token is refused by the API: {st}")
            else:
                nxt = json.loads(body).get("items", [])
                chk["next_page_items"] = len(nxt)
                chk["next_page_first_is_item_after_last_printed"] = bool(nxt) and typed(scrub(nxt[0], keys, {})) == typed(scrub(all_[n], keys, {})) if n < len(all_) else False
                if not chk["next_page_first_is_item_after_last_printed"]:
                    bad.append("the next page does not start right after the last item printed")
        else:
            chk["nothing_follows"] = n == len(all_)
            if n < len(all_):
                bad.append(f"no token, but {len(all_) - n} items follow")
        row["limit_check"] = chk
        if bad:
            row["equal"] = "no"
            row["diffs"] = list(row.get("diffs") or []) + bad

    def phase_reads(self, mode):
        q0 = self.quiet(20)
        say(f"{mode}: quiet at event {q0[0]}, revision {q0[1]}; load {open('/proc/loadavg').read().split()[0]}")
        for spec in self.reads():
            if mode == "pages" and spec["kind"] != "list":
                continue
            if mode == "pages" and "--limit" in spec["argv"]:
                continue
            r = self.run_read(spec, mode)
            say(f"  [{mode}] {spec['leaf']} {spec.get('variant','')}: exit {r['exit']} parses {r['parses']} equal {r.get('equal')} "
                f"{(r.get('diffs') or [''])[0][:100]}")
        q1 = self.quiet(2)
        self.add(phase=mode, leaf="(quiet check)", mode=mode, exit=0, parses=None, equal="yes" if q0 == q1 else "no",
                 note=f"newest event and revision at the start {q0}, at the end {q1}")

    # ------------------------------------------------------------ local commands (a machine's socket)
    def phase_local(self):
        local = LocalApi("m1")
        d = self.fx["today"]  # noqa: F841
        specs = [
            dict(leaf="local-webhook list", argv=["local-webhook", "list"], route="/v3/local/webhooks", kind="list"),
            dict(leaf="local-webhook deliveries", argv=["local-webhook", "deliveries", "lw01"], route="/v3/local/webhooks/lw01/deliveries", kind="list"),
            dict(leaf="events", argv=["events", "--daemon"], route="/v3/events?scope=daemon", kind="list", variant="--daemon"),
        ]
        for sp in specs:
            keys = ignore_for(sp["route"])
            m1, p1 = local.pages(sp["route"])
            r = lib.machine_run("m1", sp["argv"] + ["--json"])
            m2, p2 = local.pages(sp["route"])
            ok, val, why = parse_single(r.text)
            row = dict(phase="local", leaf=sp["leaf"], variant=sp.get("variant", ""), mode="socket", argv=sp["argv"] + ["--json"], exit=r.rc,
                       secs=r.secs, stdout_bytes=len(r.out), stderr=redact(r.etext)[:300], parses=ok, route=sp["route"], api_pages=len(p1))
            if r.rc != 0 or not ok:
                row.update(equal="no", diffs=[f"exit {r.rc}" if r.rc else why])
            else:
                c = {}
                s1, s2, cv = scrub(m1, keys, c), scrub(m2, keys, {}), scrub(val, keys, {})
                row["shape"] = shape(val)
                row["ignored"] = c
                if typed(s1) != typed(s2):
                    row.update(equal="moving", diffs=diff(s1, s2)[:3])
                elif typed(cv) == typed(s1):
                    row.update(equal="yes", diffs=[])
                else:
                    ds = diff(cv, s1)
                    if isinstance(val, list):
                        ds.insert(0, f"the CLI prints a bare array of {len(val)} items; the API body is an object")
                    row.update(equal="no", diffs=ds)
            self.add(**row)
            say(f"  [socket] {sp['leaf']}: exit {r.rc} parses {ok} equal {row.get('equal')} items {len(m1['items'])} pages {len(p1)}")
        self.local_status_version()

    def local_status_version(self):
        local = LocalApi("m1")
        # status: the CLI composes {"daemon","unit","local","cluster","error"} from /v3/local/status and /v3/cluster/status
        st, b1 = local.get("/v3/local/status")
        st2, c1 = local.get("/v3/cluster/status")
        r = lib.machine_run("m1", ["status", "--json"])
        ok, val, why = parse_single(r.text)
        row = dict(phase="local", leaf="status", variant="daemon running", mode="socket", argv=["status", "--json"], exit=r.rc, secs=r.secs,
                   stdout_bytes=len(r.out), stderr=redact(r.etext)[:300], parses=ok, route="/v3/local/status + /v3/cluster/status")
        if ok:
            row["shape"] = shape(val)
            keys = {"view_age_ms"}
            diffs = []
            want_local = scrub(json.loads(b1), keys, {})
            if typed(scrub(val.get("local"), keys, {})) != typed(want_local):
                diffs += ["local: " + x for x in diff(scrub(val.get("local"), keys, {}), want_local, limit=4)]
            if typed(val.get("cluster")) != typed(json.loads(c1)):
                diffs += ["cluster: " + x for x in diff(val.get("cluster"), json.loads(c1), limit=4)]
            if val.get("daemon") != "running" or val.get("error") is not None:
                diffs.append(f"daemon={val.get('daemon')!r} error={val.get('error')!r}")
            row.update(equal="no" if diffs else "yes", diffs=diffs,
                       note="`status` is composed by the CLI from two routes; compared field by field (not one API body)")
        else:
            row.update(equal="no", diffs=[why])
        self.add(**row)
        say(f"  [socket] status: exit {r.rc} parses {ok} equal {row.get('equal')}")
        st, info = local.get("/v3/local/status")
        r = lib.machine_run("m1", ["version", "--json"])
        ok, val, why = parse_single(r.text)
        info = json.loads(info)
        row = dict(phase="local", leaf="version", variant="daemon running", mode="socket", argv=["version", "--json"], exit=r.rc, secs=r.secs,
                   stdout_bytes=len(r.out), stderr=redact(r.etext)[:300], parses=ok, route="/v3/local/status (version, api_version)")
        if ok:
            row["shape"] = shape(val)
            sub = {k: info.get(k) for k in val}
            row.update(equal="yes" if typed(val) == typed(sub) else "no", diffs=[] if typed(val) == typed(sub) else diff(val, sub),
                       note="`version` prints the version and api_version that /v3/local/status reports (a subset of that body); it calls no route")
        else:
            row.update(equal="no", diffs=[why])
        self.add(**row)
        say(f"  [socket] version: exit {r.rc} parses {ok}")
        # context list: local file, no API
        r = self.cli.run(["context", "list", "--json"])
        ok, val, why = parse_single(r.text)
        rows = val.get("items") if ok and isinstance(val, dict) else None
        self.add(phase="local", leaf="context list", mode="direct", argv=["context", "list", "--json"], exit=r.rc, secs=r.secs,
                 stdout_bytes=len(r.out), stderr=redact(r.etext)[:300], parses=ok, shape=shape(val) if ok else None, equal="n/a",
                 diffs=[], note=f"{len(rows) if rows is not None else '?'} rows; next_page_token {val.get('next_page_token') if ok and isinstance(val, dict) else '?'}; no API behind it")
        say(f"  [direct] context list: exit {r.rc} parses {ok} rows {len(rows) if rows is not None else '?'}")

    # ------------------------------------------------------------ the counts of every listable kind
    def phase_counts(self):
        """Every listable kind must have 23 items or more before anything is compared: the count of each, read with curl (and the
        CLI for the contexts), recorded as one row per kind."""
        fx = self.fx
        d = fx["today"]
        local = LocalApi("m1")
        cost_body = {"start": d, "end": d, "group_by": ["app_id"], "labels": {}, "daily": False, "prices": None}
        kinds = [
            ("machines", "/v3/machines", None), ("apps", "/v3/apps", None), ("app pods pods23", "/v3/apps/pods23/pods", None),
            ("app history hist23", "/v3/apps/hist23/history", None), ("app sources target", "/v3/apps/target/sources", None),
            ("jobs", "/v3/jobs", None), ("job runs", "/v3/runs", None), ("job runs runs23", "/v3/runs?job_id=runs23", None),
            ("token list", "/v3/tokens", None), ("secret list", "/v3/secrets", None), ("cert list", "/v3/certificates", None),
            ("volumes", "/v3/volumes", None), ("usage", f"/v3/usage?start={d}&end={d}", None),
            ("costs", "/v3/usage:costs", cost_body), ("webhook list", "/v3/webhooks", None),
            ("webhook deliveries wh01", "/v3/webhooks/wh01/deliveries", None), ("events", "/v3/events", None),
        ]
        for name, route, post in kinds:
            merged, pages = self.api.pages(route, post)
            n = len(merged["items"])
            extra = ""
            if name == "machines":
                st = {}
                for m in merged["items"]:
                    st[m["state"]] = st.get(m["state"], 0) + 1
                extra = f"; states {st}"
            self.add(phase="counts", leaf=name, mode="curl", exit=0, parses=None, equal="yes" if n >= 23 else "no", items=n, api_pages=len(pages),
                     diffs=[] if n >= 23 else [f"{n} items"], note=f"{n} items in {len(pages)} page(s) at the default page size{extra}")
            say(f"  [counts] {name}: {n}{extra}")
        for name, route in (("local-webhook list", "/v3/local/webhooks"), ("local-webhook deliveries lw01", "/v3/local/webhooks/lw01/deliveries"),
                            ("events --daemon", "/v3/events?scope=daemon")):
            merged, pages = local.pages(route)
            n = len(merged["items"])
            self.add(phase="counts", leaf=name, mode="socket m1", exit=0, parses=None, equal="yes" if n >= 23 else "no", items=n, api_pages=len(pages),
                     diffs=[] if n >= 23 else [f"{n} items"], note=f"{n} items in {len(pages)} page(s) on the socket of machine 1")
            say(f"  [counts] {name}: {n}")
        r = self.cli.run(["context", "list", "--json"])
        ok, val, _ = parse_single(r.text)
        n = len(val["items"]) if ok else 0
        self.add(phase="counts", leaf="context list", mode="cli", exit=r.rc, parses=ok, equal="yes" if n >= 23 else "no", items=n,
                 diffs=[] if n >= 23 else [f"{n} items"], note=f"{n} rows")
        say(f"  [counts] context list: {n}")

    # ------------------------------------------------------------ the same data as text, without --json
    # Fixed before the run. Without --json a command prints text for people (v3.md "Command line": a table for a list, `key value`
    # lines for an object, one line for a change). For every read command of the first two sections:
    #   * exit 0 and stdout is not JSON: it does not parse as one value and not every line parses as a value;
    #   * a list prints a table: one header line, then one line for each item of the list (the same list that curl reads, every page),
    #     in the same order, and the line of an item holds the item's identity as a whole word (TEXT_KEY: the `id`, or the `name`);
    #     where the items of a kind have no identity of their own (TEXT_KEY None) only the number of lines counts;
    #   * an object holds its identity (where it has one) as a word, and every top-level key of the API body at the start of a
    #     line (`key value`); a key that is missing is reported (kv_missing) and judges the line.
    TEXT_KEY = {"machines": "id", "apps": "id", "app pods": "id", "app history": "id", "app sources": "id", "jobs": "id",
                "job runs": "id", "token list": "id", "secret list": "name", "cert list": "id", "volumes": "volume_id",
                "webhook list": "id", "webhook deliveries": "event_id", "events": "id", "context list": "name",
                "local-webhook list": "name", "local-webhook deliveries": None, "usage": None, "costs": None}
    TEXT_OBJECT_KEY = {"cluster status": "id", "machine get": "id", "app get": "id", "job get": "id", "job run get": "id",
                       "secret get": "name", "cert get": "id", "volume get": "volume_id", "webhook get": "id", "app status": "app_id"}

    @staticmethod
    def not_json(text):
        ok1, _, _ = parse_single(text)
        ok2, vals, _ = parse_lines(text)
        return not ok1 and not (ok2 and vals)

    def judge_text(self, leaf, text, rc, body, kind):
        """(ok, diffs, extra) for one plain output against the API body (a merged list, or an object)."""
        diffs, extra = [], {}
        if rc != 0:
            diffs.append(f"exit {rc}")
        if not self.not_json(text):
            diffs.append("stdout is JSON")
        lines = [ln for ln in text.split("\n") if ln.strip()]
        if kind == "list":
            items = body["items"]
            rows = lines[1:]
            extra.update(rows=len(rows), items=len(items))
            if len(rows) != len(items):
                diffs.append(f"{len(rows)} rows for {len(items)} items")
            key = self.TEXT_KEY.get(leaf)
            if key is not None:
                miss = [i for i, (it, ln) in enumerate(zip(items, rows)) if str(it.get(key)) not in ln.split()]
                extra["identity_key"] = key
                extra["identity_missing"] = len(miss)
                if miss:
                    diffs.append(f"{len(miss)} rows do not hold the {key} of the item (first: row {miss[0] + 1})")
        else:
            key = self.TEXT_OBJECT_KEY.get(leaf)
            if key is not None and isinstance(body, dict) and body.get(key) is not None and str(body[key]) not in text.split():
                diffs.append(f"the {key} {body[key]!r} is not in the text")
            if isinstance(body, dict):
                missing = [k for k in body if not re.search(r"^" + re.escape(k) + r"\s", text, re.M)]
                extra["kv_missing"] = missing
                if missing:
                    diffs.append(f"keys not at the start of a line: {missing[:6]}")
        return not diffs, diffs, extra

    def text_row(self, spec, r, ok, diffs, extra, mode="plain"):
        row = dict(phase="text", leaf=spec["leaf"], variant=spec.get("variant", ""), mode=mode, argv=list(r.argv), exit=r.rc, secs=r.secs,
                   stdout_bytes=len(r.out), stderr=redact(r.etext)[:200], text_ok=ok, equal="n/a", parses=None, diffs=diffs, **extra)
        return self.add(**row)

    def phase_text(self):
        q0 = self.quiet(20)
        say(f"text: quiet at event {q0[0]}")
        for spec in self.reads():
            kind = spec["kind"]
            route, post = spec["route"], spec.get("post")
            if kind == "page":
                st, b = self.api.get(route)
                body, k = json.loads(b), "list"
            elif kind == "list":
                body, _ = self.api.pages(route, post)
                k = "list"
            else:
                body, k = self.api.json(route), "single"
            r = self.cli.run(list(spec["argv"]), timeout=180)
            ok, diffs, extra = self.judge_text(spec["leaf"], r.text, r.rc, body, k)
            self.text_row(spec, r, ok, diffs, extra)
            say(f"  [text] {spec['leaf']} {spec.get('variant', '')}: exit {r.rc} ok {ok} {diffs[:1]}")
        local = LocalApi("m1")
        for leaf, argv, route in (("local-webhook list", ["local-webhook", "list"], "/v3/local/webhooks"),
                                  ("local-webhook deliveries", ["local-webhook", "deliveries", "lw01"], "/v3/local/webhooks/lw01/deliveries"),
                                  ("events", ["events", "--daemon"], "/v3/events?scope=daemon")):
            body, _ = local.pages(route)
            r = lib.machine_run("m1", argv)
            ok, diffs, extra = self.judge_text("events" if leaf == "events" else leaf, r.text, r.rc, body, "list")
            self.text_row(dict(leaf=leaf, variant="--daemon" if leaf == "events" else ""), r, ok, diffs, extra, mode="plain@m1")
            say(f"  [text] {leaf}: exit {r.rc} ok {ok} {diffs[:1]}")
        r = self.cli.run(["context", "list"])
        body = json.loads(self.cli.run(["context", "list", "--json"]).text)
        ok, diffs, extra = self.judge_text("context list", r.text, r.rc, body, "list")
        self.text_row(dict(leaf="context list"), r, ok, diffs, extra)
        for leaf, argv in (("status", ["status"]), ("version", ["version"])):
            r = lib.machine_run("m1", argv)
            diffs = ([f"exit {r.rc}"] if r.rc else []) + (["stdout is JSON"] if not self.not_json(r.text) else []) + (["stdout is empty"] if not r.text.strip() else [])
            self.text_row(dict(leaf=leaf), r, not diffs, diffs, {}, mode="plain@m1")
            say(f"  [text] {leaf}: exit {r.rc} ok {not diffs}")
        # logs and streams, as text: a finished read of 20 lines, the lines of a run, the journal, and 10 s of two follows
        fx = self.fx
        r = self.cli.run(["app", "logs", "quiet"], timeout=60)
        lines = [ln for ln in r.text.split("\n") if ln.strip()]
        diffs = ([f"exit {r.rc}"] if r.rc else []) + (["stdout is JSON"] if not self.not_json(r.text) else [])
        if len(lines) != 20 or not all(f"quiet-line-{i}" in ln.split() for i, ln in enumerate(lines, 1)):
            diffs.append(f"{len(lines)} lines; the 20 lines quiet-line-1..20 are not all there in order")
        self.text_row(dict(leaf="app logs", variant="quiet"), r, not diffs, diffs, {"lines": len(lines)})
        r = self.cli.run(["job", "run", "logs", fx["run_id"]], timeout=60)
        lines = [ln for ln in r.text.split("\n") if ln.strip()]
        diffs = ([f"exit {r.rc}"] if r.rc else []) + (["stdout is JSON"] if not self.not_json(r.text) else [])
        if not any("run-output" in ln for ln in lines):
            diffs.append(f"{len(lines)} lines; the run's line `run-output` is not there")
        self.text_row(dict(leaf="job run logs", variant="runs23"), r, not diffs, diffs, {"lines": len(lines)})
        r = lib.machine_run("m1", ["logs"], timeout=120)
        lines = [ln for ln in r.text.split("\n") if ln.strip()]
        diffs = ([f"exit {r.rc}"] if r.rc else []) + (["stdout is JSON"] if not self.not_json(r.text) else []) + ([] if lines else ["no line"])
        self.text_row(dict(leaf="logs"), r, not diffs, diffs, {"lines": len(lines)}, mode="plain@m1")
        for leaf, variant, argv, where in (("app logs", "--follow ticker", ["app", "logs", "ticker", "--follow"], "host"),
                                           ("events", "--follow", ["events", "--follow"], "host")):
            holder = {}
            th = threading.Thread(target=lambda a=argv: holder.update(r=self.cli.run(a, interrupt_after=10, timeout=100)))
            th.start()
            if leaf == "events":
                time.sleep(2)
                self.cli.run(["job", "trigger", "runs23"])
            th.join()
            r = holder["r"]
            lines = [ln for ln in r.text.split("\n") if ln.strip()]
            diffs = (["stdout is JSON"] if not self.not_json(r.text) else []) + ([] if lines else ["no line in 10 s"])
            if leaf == "app logs" and not all("tick-" in ln for ln in lines):
                diffs.append("a line is not a tick line")
            self.text_row(dict(leaf=leaf, variant=variant), r, not diffs, diffs, {"lines": len(lines)}, mode="plain stream 10 s")
            say(f"  [text] {leaf} {variant}: lines {len(lines)} exit {r.rc} ok {not diffs}")
        q1 = self.quiet(2)
        say(f"text: events {q0[0]} -> {q1[0]}")

    # ------------------------------------------------------------ streams
    def stream_case(self, leaf, variant, argv, where="host", seconds=10, during=None, oracle=None, ctx=None, note=""):
        cli = ctx or self.cli
        holder = {}

        def go():
            if where == "host":
                holder["r"] = cli.run(argv, interrupt_after=seconds, timeout=seconds + 90)
            else:
                holder["r"] = lib.machine_run(where, argv, interrupt_after=seconds)

        th = threading.Thread(target=go)
        th.start()
        if during:
            time.sleep(2)
            during()
        th.join()
        r = holder["r"]
        ok, vals, why = parse_lines(r.text)
        row = dict(phase="streams", leaf=leaf, variant=variant, mode="stream" if where == "host" else f"stream@{where}", argv=argv,
                   exit=r.rc, secs=r.secs, stdout_bytes=len(r.out), parses=ok, lines=len(vals), stderr=redact(r.etext)[:300],
                   equal="n/a", diffs=[], note=note, stopped_by_sigint=r.timed_out)
        if not ok:
            row["diffs"].append(why)
        if oracle and vals:
            eq, ds, n = oracle(vals)
            row.update(equal=eq, diffs=row["diffs"] + ds, oracle_note=n)
        elif oracle:
            row["oracle_note"] = "no line to compare"
        self.add(**row)
        say(f"  [stream] {leaf} {variant}: exit {r.rc} lines {len(vals)} parses {ok} equal {row['equal']} {row['diffs'][:1]} stderr {redact(r.etext)[:80]!r}")
        return row, vals, r

    def oracle_events(self, vals):
        ids = [v.get("id") for v in vals]
        lo = min(i for i in ids if isinstance(i, int))
        merged, _ = self.api.pages(f"/v3/events?cursor={lo - 1}")
        by = {e["id"]: e for e in merged["items"]}
        bad = [f"event {v.get('id')}: not the API's event" for v in vals if v.get("id") not in by or typed(by[v["id"]]) != typed(v)]
        hi = max(ids)
        want = [e["id"] for e in merged["items"] if lo <= e["id"] <= hi]
        extra = []
        if ids != want:
            extra.append(f"ids printed {len(ids)} (first {ids[:3]}, last {ids[-3:]}) differ from the API's {len(want)} ids between {lo} and {hi}: "
                         f"duplicates {len(ids) - len(set(ids))}, missing {sorted(set(want) - set(ids))[:5]}")
        return ("no" if bad or extra else "yes"), bad[:4] + extra, f"{len(vals)} lines, ids {lo}..{hi}"

    def oracle_daemon_events(self, vals):
        merged, _ = LocalApi("m1").pages("/v3/events?scope=daemon")
        by = {e["id"]: e for e in merged["items"]}
        bad = [f"event {v.get('id')}: not the API's daemon event" for v in vals if v.get("id") not in by or typed(by[v["id"]]) != typed(v)]
        return ("no" if bad else "yes"), bad[:4], f"{len(vals)} lines of the daemon's {len(by)} events"

    def oracle_log_lines(self, path, exact=False):
        def f(vals):
            st, body = self.api.get(path)
            ok, api_vals, why = parse_lines(body.decode("utf-8", errors="replace"))
            if not ok:
                return "no", [f"the API's own stream does not parse: {why}"], ""
            if exact:
                same = typed(vals) == typed(api_vals)
                return ("yes" if same else "no"), ([] if same else diff(vals, api_vals)), f"{len(vals)} lines vs {len(api_vals)} from curl"
            known = {json.dumps(x, sort_keys=True) for x in api_vals}
            bad = [i for i, v in enumerate(vals) if json.dumps(v, sort_keys=True) not in known]
            return ("no" if bad else "yes"), [f"{len(bad)} of {len(vals)} lines are not a line of the API's log (first: line {bad[0] + 1})"] if bad else [], \
                f"{len(vals)} lines, all in the API's {len(api_vals)} retained lines" if not bad else ""
        return f

    def phase_streams(self):
        fx = self.fx
        q0 = self.quiet(10)
        say(f"streams: quiet at event {q0[0]}")

        def trigger_one():
            self.cli.run(["job", "trigger", "runs23"])

        self.stream_case("events", "--follow", ["events", "--follow", "--json"], during=trigger_one, oracle=self.oracle_events,
                         note="a run of runs23 is started 2 s after the start")
        self.stream_case("app logs", "--follow", ["app", "logs", "ticker", "--follow", "--json"],
                         oracle=self.oracle_log_lines("/v3/apps/ticker/logs"), note="ticker prints one line a second")
        r = self.cli.run(["job", "trigger", "longjob"])
        long_run = r.text.split()[1]
        fx["long_run"] = long_run
        time.sleep(3)
        self.stream_case("job run logs", "--follow", ["job", "run", "logs", long_run, "--follow", "--json"],
                         oracle=self.oracle_log_lines(f"/v3/runs/{long_run}/logs"), note="run of longjob, one line a second")
        def restart_m1():
            subprocess.run(["docker", "exec", lib.live.container("m1"), "systemctl", "restart", "nca"], capture_output=True, timeout=120)

        self.stream_case("events", "--follow --daemon (machine 1)", ["events", "--follow", "--daemon", "--json"], where="m1", seconds=15,
                         during=restart_m1, oracle=self.oracle_daemon_events, note="daemon events come from a start or a stop of the daemon: it is restarted 2 s after the start; "
                         "15 s instead of 10 so that the reconnect fits")
        self.wait_cluster(120)
        self.stream_case("logs", "--follow (machine 1, journal)", ["logs", "--follow", "--json"], where="m1",
                         note="journalctl -o json of unit nca, 10 s")
        # the non-streaming forms of the same commands print one JSON object per line too
        self.stream_case("app logs", "(no --follow) quiet", ["app", "logs", "quiet", "--json"], seconds=60,
                         oracle=self.oracle_log_lines("/v3/apps/quiet/logs", exact=True), note="20 retained lines; a finished read, not a follow")
        self.stream_case("app logs", "--tail 5 --stream stdout", ["app", "logs", "quiet", "--tail", "5", "--stream", "stdout", "--json"], seconds=60,
                         oracle=self.oracle_log_lines("/v3/apps/quiet/logs?tail=5&stream=stdout", exact=True))
        self.stream_case("job run logs", "(no --follow) runs23", ["job", "run", "logs", fx["run_id"], "--json"], seconds=60,
                         oracle=self.oracle_log_lines(f"/v3/runs/{fx['run_id']}/logs", exact=True))
        self.stream_case("logs", "(no --follow, machine 1, journal)", ["logs", "--json"], where="m1", seconds=120,
                         note="the whole journal of the unit")
        q1 = self.quiet(2)
        say(f"streams: events {q0[0]} -> {q1[0]} (the runs and the stream's own effects)")

    # ------------------------------------------------------------ broken connections
    def phase_breaks(self):
        fx = self.fx

        def trigger_three():
            for _ in range(3):
                self.cli.run(["job", "trigger", "runs23"])
                time.sleep(1.5)

        # 1. events: the proxy cuts the stream in the middle of a line, once; the CLI reconnects with the last id
        sock, log = self.start_proxy("cut1", cut_after=777)
        c = lib.Cli(self.a.bin, self.work / "home", socket=sock)
        self.stream_case("events", "--follow, cut after 777 bytes", ["events", "--follow", "--json", "--context", "local"], seconds=20, during=trigger_three,
                         oracle=self.oracle_events, ctx=c, note="the proxy ends the first stream without the last chunk, inside a line")
        # 2. app logs: the proxy cuts the first stream inside a line; `app logs` does not reconnect
        sock2, log2 = self.start_proxy("cut2", cut_after=3333)
        c2 = lib.Cli(self.a.bin, self.work / "home", socket=sock2)
        self.stream_case("app logs", "--follow, cut after 3333 bytes", ["app", "logs", "ticker", "--follow", "--json", "--context", "local"], seconds=15,
                         oracle=self.oracle_log_lines("/v3/apps/ticker/logs"), ctx=c2, note="cut inside a line; app logs --follow does not reconnect")
        self.stop_proxies()
        # 3. the daemon the context points at stops under two followed streams
        holder = {}

        def go(name, argv):
            holder[name] = self.cli.run(argv, timeout=120)

        ths = [threading.Thread(target=go, args=("ev", ["events", "--follow", "--json"])),
               threading.Thread(target=go, args=("lg", ["app", "logs", "ticker", "--follow", "--json"]))]
        for t in ths:
            t.start()
        time.sleep(5)
        t_stop = time.monotonic()
        subprocess.run(["docker", "exec", lib.live.container("m1"), "systemctl", "stop", "nca"], capture_output=True, timeout=120)
        for t in ths:
            t.join()
        for name, leaf, var in (("ev", "events", "--follow, daemon stopped under it"), ("lg", "app logs", "--follow, daemon stopped under it")):
            r = holder[name]
            ok, vals, why = parse_lines(r.text)
            self.add(phase="breaks", leaf=leaf, variant=var, mode="stream", argv=["--follow", "--json"], exit=r.rc, secs=r.secs,
                     stdout_bytes=len(r.out), parses=ok, lines=len(vals), stderr=redact(r.etext)[:900], equal="n/a",
                     diffs=[] if ok else [why], note=f"ended {round(time.monotonic() - t_stop - 0, 1)} s after the stop began")
            say(f"  [break] {leaf} {var}: exit {r.rc} stdout lines {len(vals)} parses {ok}; stderr {redact(r.etext)[-160:]!r}")
        subprocess.run(["docker", "exec", lib.live.container("m1"), "systemctl", "start", "nca"], capture_output=True, timeout=120)
        self.wait_cluster(120)

    @staticmethod
    def real(m):
        """The four machines of the cluster (.11 to .14); the other 19 listed machines are enrolled identities (`joining`)."""
        return m["address"].split(":")[0] in {f"{SUBNET}.1{i}" for i in (1, 2, 3, 4)}

    def wait_cluster(self, secs):
        deadline = time.monotonic() + secs
        while time.monotonic() < deadline:
            try:
                ms = [m for m in self.api.pages("/v3/machines")[0]["items"] if self.real(m)]
                if len(ms) == 4 and all(m["state"] == "active" for m in ms):
                    return
            except Exception:
                pass
            time.sleep(3)
        raise SystemExit("the cluster is not back with its 4 real machines active")

    # ------------------------------------------------------------ state-changing commands
    def st(self, leaf, argv, where="host", stdin=None, secret=False, variant="", readback=None, timeout=300, note=""):
        """One state-changing command with --json: exit, one JSON value, and (where the body is the resource) a read after it."""
        full = list(argv) + ["--json"]
        if where == "host":
            r = self.cli.run(full, stdin=stdin, timeout=timeout)
        else:
            r = lib.machine_run(where, full, stdin=stdin, timeout=timeout)
        ok, val, why = parse_single(r.text)
        row = dict(phase="state", leaf=leaf, variant=variant, mode="state" if where == "host" else f"state@{where}", argv=full, exit=r.rc,
                   secs=r.secs, stdout_bytes=len(r.out), parses=ok, stderr=redact(r.etext)[:300], equal="n/a", diffs=[], note=note)
        if ok:
            row["shape"] = shape(val)
        else:
            row["diffs"].append(why)
        if secret and ok and isinstance(val, dict):
            row["secret_keys_in_stdout"] = sorted(k for k in val if k in SECRET_KEYS)
        if readback and ok and r.rc == 0:
            route, keys = readback
            st, body = self.api.get(route)
            if st == 200:
                same = typed(scrub(val, keys, {})) == typed(scrub(json.loads(body), keys, {}))
                row["equal"] = "yes" if same else "no"
                row["readback"] = route
                if not same:
                    row["diffs"] += diff(scrub(val, keys, {}), scrub(json.loads(body), keys, {}))
            else:
                row["readback"] = f"{route}: {st}"
        self.add(**row)
        say(f"  [state] {leaf} {variant}: exit {r.rc} parses {ok} {row.get('shape')} equal {row['equal']} {row['diffs'][:1]}"
            f"{' stderr ' + repr(redact(r.etext)[:100]) if r.etext.strip() else ''}")
        return val if ok else None

    def wait_state(self, what, fn, secs=120):
        deadline = time.monotonic() + secs
        while time.monotonic() < deadline:
            try:
                if fn():
                    return True
            except Exception:
                pass
            time.sleep(2)
        say(f"  (timeout waiting for {what})")
        return False

    def app_ready(self, id):
        st, b = self.api.get(f"/v3/apps/{id}/status")
        return st == 200 and json.loads(b).get("state") == "ready"

    def machine_by_address(self, addr):
        for m in self.api.pages("/v3/machines")[0]["items"]:
            if m["address"].startswith(addr):
                return m
        return None

    def phase_state(self):
        import tempfile
        img = lib.REGISTRY_IMAGE
        d = self.work / "disposable"
        d.mkdir(exist_ok=True)
        key = lib.live.api_key()
        q0 = self.quiet(10)
        say(f"state: quiet at event {q0[0]}, revision {q0[1]}")
        # contexts
        self.st("context add", ["context", "add", "d1", "--endpoint", f"https://{SUBNET}.12:7400", "--api-key-stdin"], stdin=key + "\n")
        self.st("context use", ["context", "use", "d1"])
        self.st("context use", ["context", "use", "c1"], variant="back to c1")
        # secret
        self.st("secret set", ["secret", "set", "dsec", "--value-stdin"], stdin="disposable", readback=("/v3/secrets/dsec", set()))
        self.st("secret remove", ["secret", "remove", "dsec"])
        # token
        t = self.st("token create", ["token", "create", "--scope", "read", "--expires-in", "1h"], secret=True)
        if isinstance(t, dict) and t.get("id"):
            self.st("token revoke", ["token", "revoke", t["id"]])
        # certificate
        subprocess.run(["bash", "-c", f"cd {d} && openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -keyout ca.key -out ca.pem -days 30 "
                        f"-subj /CN=cor025d-ca -addext basicConstraints=critical,CA:TRUE -addext keyUsage=critical,keyCertSign,cRLSign 2>/dev/null && "
                        f"openssl genpkey -algorithm EC -pkeyopt ec_paramgen_curve:P-256 -out d.key 2>/dev/null && "
                        f"openssl req -new -key d.key -out d.csr -subj /CN=d.edge.test 2>/dev/null && "
                        f"printf 'basicConstraints=CA:FALSE\\nkeyUsage=digitalSignature\\nextendedKeyUsage=serverAuth\\nsubjectAltName=DNS:d.edge.test\\n' > d.ext && "
                        f"openssl x509 -req -in d.csr -CA ca.pem -CAkey ca.key -CAcreateserial -out d.pem -days 20 -extfile d.ext 2>/dev/null"], check=True)
        c = self.st("cert add", ["cert", "add", str(d / "d.pem"), str(d / "d.key"), str(d / "ca.pem")])
        if isinstance(c, dict) and c.get("id"):
            self.st("cert remove", ["cert", "remove", c["id"]])
        # deploy: preview, apply, apply with --wait; the disposable app, job and webhook
        app = lambda extra=None: {"kind": "app", "spec": {"id": "dapp", "image": img, "command": ["sleep", "86400"], "port": None, "scale": 1,  # noqa: E731
                                                          "reserved_cpu": 0.01, "reserved_memory": 8 * 1024 * 1024, "stop_timeout": 2000, **(extra or {})}}
        job = {"kind": "job", "spec": {"id": "djob", "image": img, "command": ["true"], "reserved_cpu": 0.01, "reserved_memory": 8 * 1024 * 1024,
                                       "stop_timeout": 2000}}
        hook = {"kind": "webhook", "spec": {"id": "dwh", "url": f"https://{SUBNET}.30:9443/hook", "events": ["app.deleted"], "secret": {"secret": "wk"}}}
        f1 = d / "d1.json"
        f1.write_text(json.dumps({"resources": [app(), job, hook]}))
        self.st("deploy", ["deploy", "-f", str(f1), "--dry-run"], variant="--dry-run")
        self.st("deploy", ["deploy", "-f", str(f1)], variant="apply")
        self.wait_state("dapp ready", lambda: self.app_ready("dapp"), 120)
        f2 = d / "d2.json"
        f2.write_text(json.dumps({"resources": [app({"env": {"V": "2"}})]}))
        self.st("deploy", ["deploy", "-f", str(f2), "--wait", "120s"], variant="--wait 120s")
        # the disposable app
        self.st("app stop", ["app", "stop", "dapp"])
        self.st("app start", ["app", "start", "dapp"])
        self.wait_state("dapp ready", lambda: self.app_ready("dapp"), 90)
        self.st("app restart", ["app", "restart", "dapp"])
        self.wait_state("dapp ready", lambda: self.app_ready("dapp"), 90)
        self.st("app set-max-runtime", ["app", "set-max-runtime", "dapp", "1h"])
        hist = self.api.pages("/v3/apps/dapp/history")[0]["items"]
        self.st("app rollback", ["app", "rollback", "dapp", str(hist[-1]["id"])], note=f"to revision {hist[-1]['id']} of {len(hist)}")
        self.wait_state("dapp ready", lambda: self.app_ready("dapp"), 90)
        self.st("app remove", ["app", "remove", "dapp"])
        # the disposable job
        self.st("job pause", ["job", "pause", "djob"])
        self.st("job resume", ["job", "resume", "djob"])
        run = self.st("job trigger", ["job", "trigger", "djob"])
        self.wait_state("djob run finished", lambda: all(x["state"] in ("succeeded", "failed", "cancelled", "skipped")
                                                         for x in self.api.pages("/v3/runs?job_id=djob")[0]["items"]), 60)
        if self.fx.get("long_run"):
            self.st("job run cancel", ["job", "run", "cancel", self.fx["long_run"]])
        else:
            r = self.cli.run(["job", "trigger", "longjob"])
            self.st("job run cancel", ["job", "run", "cancel", r.text.split()[1]])
        self.st("job remove", ["job", "remove", "djob"])
        # the disposable webhook
        self.st("webhook test", ["webhook", "test", "dwh"])
        self.st("webhook remove", ["webhook", "remove", "dwh"])
        # daemon-local webhook on machine 1
        self.st("local-webhook create", ["local-webhook", "create", "--name", "dlw", "--url", f"http://{SUBNET}.30:9443/hook", "--events", "daemon.stopping"], where="m1")
        self.st("local-webhook update", ["local-webhook", "update", "dlw", "--url", f"http://{SUBNET}.30:9443/other"], where="m1")
        self.st("local-webhook test", ["local-webhook", "test", "dlw"], where="m1")
        self.st("local-webhook delete", ["local-webhook", "delete", "dlw"], where="m1")
        # a retained volume to dispose of
        vol_app = app({"id": "dvol", "volumes": {"/data": {"name": "dv", "type": "local", "size": 1048576, "retain": True}}})
        f3 = d / "d3.json"
        f3.write_text(json.dumps({"resources": [vol_app]}))
        self.cli.run(["deploy", "-f", str(f3)])
        self.wait_state("dvol ready", lambda: self.app_ready("dvol"), 120)
        self.cli.run(["app", "remove", "dvol"])
        time.sleep(5)
        ret = self.api.pages("/v3/volumes?state=retained")[0]["items"]
        if ret:
            self.st("volume remove", ["volume", "remove", ret[0]["volume_id"]], note=f"{len(ret)} retained volume(s)")
        else:
            self.add(phase="state", leaf="volume remove", mode="state", exit=None, parses=None, equal="n/a", diffs=["no retained volume to remove"],
                     note="the removed app left no retained volume")
        # backups
        bf = self.work / "disposable" / "backup.db"
        bf.unlink(missing_ok=True)
        v = self.st("cluster backup", ["cluster", "backup", "--out", str(bf)], note="through the context (GET /v3/backup)")
        if isinstance(v, dict) and bf.exists():
            self.rows[-1]["file_bytes"] = bf.stat().st_size
        self.st("cluster backup", ["cluster", "backup", "--out", "/tmp/cor025.db"], where="m1", variant="local socket", note="POST /v3/local/backup")
        ra = self.work / "disposable" / "authority.json"
        ra.unlink(missing_ok=True)
        v = self.st("cluster restore-authority", ["cluster", "restore-authority", "--out", str(ra)])
        if isinstance(v, dict) and ra.exists():
            self.rows[-1]["file_sha256"] = hashlib.sha256(ra.read_bytes()).hexdigest()[:12]
            self.rows[-1]["equal_sha"] = hashlib.sha256(ra.read_bytes()).hexdigest() == v.get("sha256")
        # machines
        m3 = self.machine_by_address(f"{SUBNET}.13")
        self.st("machine label", ["machine", "label", m3["id"], "cor025=1"], readback=(f"/v3/machines/{m3['id']}", {"last_seen"}))
        inv = self.st("machine invite", ["machine", "invite", "--role", "worker", "--label", "pool=cor025"], secret=True)
        join_token = inv.get("value") if isinstance(inv, dict) else None
        # prices and machine scale were fixtures of `costs` and `machine-scale get`; read before, removed now
        self.st("prices remove", ["prices", "remove"])
        self.st("machine-scale remove", ["machine-scale", "remove"])
        # the worker machine 3: drain, leave, join again, stop and start, remove, uninstall, install, init
        self.st("machine drain", ["machine", "drain", m3["id"]], timeout=300)
        self.st("machine leave", ["machine", "leave"], where="m3", timeout=900)
        self.st("status", ["status"], where="m3", variant="left the cluster")
        self.st("version", ["version"], where="m3", variant="daemon running")
        if join_token:
            self.st("join", ["join", "--peer", f"{SUBNET}.11:7400", "--token-stdin", "--advertise", f"{SUBNET}.13:7400"], where="m3",
                    stdin=join_token + "\n", timeout=300)
        self.wait_state("m3 active again", lambda: (self.machine_by_address(f"{SUBNET}.13") or {}).get("state") == "active", 180)
        self.st("status", ["status"], where="m3", variant="daemon running, joined")
        self.st("stop", ["stop"], where="m3")
        self.st("status", ["status"], where="m3", variant="daemon stopped")
        self.st("version", ["version"], where="m3", variant="daemon stopped")
        self.st("start", ["start"], where="m3")
        self.wait_state("m3 socket", lambda: lib.machine_run("m3", ["status", "--json"]).rc == 0, 90)
        self.st("restart", ["restart"], where="m3")
        self.wait_state("m3 socket", lambda: lib.machine_run("m3", ["status", "--json"]).rc == 0, 90)
        m3 = self.machine_by_address(f"{SUBNET}.13")
        self.wait_state("m3 active", lambda: (self.machine_by_address(f"{SUBNET}.13") or {}).get("state") == "active", 120)
        self.st("machine drain", ["machine", "drain", m3["id"]], variant="again, before remove", timeout=300)
        self.st("machine remove", ["machine", "remove", m3["id"]])
        self.st("uninstall", ["uninstall", "--purge"], where="m3")
        self.st("install", ["install"], where="m3", timeout=120)
        init = self.st("init", ["init", "--name", "cor025d", "--advertise", f"{SUBNET}.13:7400"], where="m3", secret=True, timeout=300,
                       note="a new one-machine cluster on the disposable machine")
        self.st("status", ["status"], where="m3", variant="new one-machine cluster")
        q1 = self.quiet(2)
        say(f"state: done; events {q0[0]} -> {q1[0]}")

    # ------------------------------------------------------------ the table
    def report(self, res):
        by = {}
        for r in self.rows:
            by.setdefault(r.get("leaf"), []).append(r)
        lines = ["command\truns\texit\tparses\tequal_to_api_body\tplain_is_json\ttext_ok\tdifference"]
        md = ["| command | runs | exit | parses | equal to the API body | plain text ok | difference |", "|---|---|---|---|---|---|---|"]
        missing = []
        for leaf in res["leaves"]:
            rs = by.get(leaf, [])
            if not rs:
                missing.append(leaf)
                lines.append(f"{leaf}\t0\tnot run\t-\t-\t-\tno run recorded")
                md.append(f"| {leaf} | 0 | not run | - | - | no run recorded |")
                continue
            rs_text = [r for r in rs if r.get("phase") == "text"]
            rs = [r for r in rs if r.get("phase") != "text"]
            text_ok = "-" if not rs_text else ("yes" if all(r.get("text_ok") for r in rs_text) else "no")
            tdiffs = []
            for r in rs_text:
                for x in r.get("diffs") or []:
                    t = f"[plain {r.get('variant') or r.get('mode')}] {x}"
                    if t not in tdiffs:
                        tdiffs.append(t)
            if not rs:
                rs = rs_text
            exits = sorted({str(r.get("exit")) for r in rs})
            parses = "yes" if all(r.get("parses") for r in rs) else ("no" if any(r.get("parses") is False for r in rs) else "-")
            eq = {r.get("equal") for r in rs}
            equal = "no" if "no" in eq else ("moving" if "moving" in eq else ("yes" if "yes" in eq else "n/a"))
            plain = {r.get("plain_is_json") for r in rs if "plain_is_json" in r}
            diffs = []
            for r in rs:
                for x in r.get("diffs") or []:
                    t = f"[{r.get('variant') or r.get('mode')}] {x}"
                    if t not in diffs:
                        diffs.append(t)
            d = "; ".join(diffs + tdiffs)[:500]
            lines.append(f"{leaf}\t{len(rs)}\t{','.join(exits)}\t{parses}\t{equal}\t{','.join(sorted(map(str, plain))) or '-'}\t{text_ok}\t{d}")
            md.append(f"| {leaf} | {len(rs)} | {','.join(exits)} | {parses} | {equal} | {text_ok} | {d.replace('|', '/')} |")
        (self.out / "table.tsv").write_text("\n".join(lines) + "\n")
        (self.out / "table.md").write_text("\n".join(md) + "\n")
        return missing

    def run(self):
        phases = self.a.phases.split(",")
        if "enumerate" in phases:
            self.phase_enumerate()
        if {"counts", "reads", "pages", "local", "text", "streams", "breaks", "state"} & set(phases):
            self.load_fixture_ids()
        if "counts" in phases:
            self.phase_counts()
        if "pages" in phases:
            sock, _ = self.start_proxy("pages", page_size=PAGE, machines_page_size=2)
            self.cli_pages = lib.Cli(self.a.bin, self.work / "home", socket=sock)
        try:
            if "reads" in phases:
                self.phase_reads("direct")
            if "pages" in phases:
                self.phase_reads("pages")
            if "local" in phases:
                self.phase_local()
            if "text" in phases:
                self.phase_text()
            if "streams" in phases:
                self.phase_streams()
            if "breaks" in phases:
                self.phase_breaks()
            if "control" in phases:
                self.phase_control()
            if "state" in phases:
                self.phase_state()
        finally:
            self.stop_proxies()
        if "state" in phases or "streams" in phases:
            self.final_machines()
        if "enumerate" in phases:
            missing = self.report(json.loads((self.out / "commands.json").read_text()))
            say(f"commands without a run: {missing}")
        self.summary()

    def final_machines(self):
        """How long the enrolled identities stay listed as `joining`: the machines at the end of the run, and the time since they were enrolled."""
        try:
            fx = json.loads((self.work / "fixtures.json").read_text())
            ms = self.api.pages("/v3/machines")[0]["items"]
        except Exception as e:  # noqa: BLE001
            self.add(phase="counts", leaf="machines (end of run)", mode="curl", exit=None, parses=None, equal="n/a", diffs=[f"not read: {e}"])
            return
        st = {}
        for m in ms:
            st[m["state"]] = st.get(m["state"], 0) + 1
        ids = set(fx.get("enrol", {}).get("identities", []))
        still = sum(1 for m in ms if m["id"] in ids and m["state"] == "joining")
        mins = round((time.time() - fx["enrol"]["enrolled_at"]) / 60, 1) if "enrol" in fx else None
        self.add(phase="counts", leaf="machines (end of run)", mode="curl", exit=0, parses=None, equal="n/a", items=len(ms), diffs=[],
                 note=f"{len(ms)} machines listed, states {st}; {still} of the {len(ids)} enrolled identities are still `joining`, {mins} minutes after they were enrolled")
        say(f"machines at the end: {len(ms)} {st}; {still} of {len(ids)} identities still joining after {mins} min")

    def phase_control(self):
        """The same reads, pages and local checks with the mutant binary, on the same cluster, in the same state."""
        a2 = argparse.Namespace(bin=self.a.control_bin, work=self.a.work, out=str(self.out / "control"), phases="reads,pages,local", control_bin=None,
                              doc=self.a.doc)
        c2 = Check(a2)
        c2.run()
        mine = {self.dev_key(r) for r in self.rows if self.deviates(r) and r.get("phase") in ("reads", "pages", "local")}
        theirs = {self.dev_key(r) for r in c2.rows if self.deviates(r)}
        res = {"only_in_control": sorted(theirs - mine), "only_in_product": sorted(mine - theirs), "product_deviations": len(mine),
               "control_deviations": len(theirs)}
        (self.out / "control-vs-product.json").write_text(json.dumps(res, indent=1))
        say(f"control: {len(theirs)} deviating checks, product {len(mine)}; only in the control: {res['only_in_control']}; only in the product: {res['only_in_product']}")

    @staticmethod
    def dev_key(r):
        return f"{r.get('leaf')} | {r.get('variant') or ''} | {r.get('mode')}"

    @staticmethod
    def deviates(r):
        ph = r.get("phase")
        if ph in ("reads", "pages", "local", "state", "counts"):
            return r.get("exit") not in (0, None) or r.get("parses") is False or r.get("equal") == "no"
        if ph == "text":
            return r.get("exit") not in (0, None, -2, 130) or r.get("text_ok") is False
        if ph == "streams":
            return r.get("parses") is False or r.get("equal") == "no"
        if ph == "breaks":
            return r.get("parses") is False
        return False

    def summary(self):
        bad = [r for r in self.rows if self.deviates(r)]
        by = {}
        for r in self.rows:
            by.setdefault(r.get("equal"), 0)
            by[r.get("equal")] += 1
        (self.out / "summary.json").write_text(json.dumps({"runs": len(self.rows), "equal_histogram": by,
                                                           "deviating": [f"{r.get('leaf')} {r.get('variant','')} [{r.get('mode')}]: " + "; ".join(r.get('diffs') or [f"exit {r.get('exit')}"])
                                                                         for r in bad]}, indent=1))
        say(f"{len(self.rows)} runs; equal {by}; deviating {len(bad)}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--bin", required=True)
    ap.add_argument("--work", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--phases", default="enumerate,counts,reads,pages,local,text")
    ap.add_argument("--control-bin", help="the mutant, for the phase `control`")
    ap.add_argument("--doc", default="docs/api/v3.md", help="the command reference (the table 'Command line' of v3.md)")
    a = ap.parse_args()
    Check(a).run()


if __name__ == "__main__":
    main()
