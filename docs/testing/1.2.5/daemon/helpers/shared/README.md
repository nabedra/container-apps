# The shared fixture of the 1.2.5 checks

For the testers of VSET-001, VLINK-001 to 007 and the older records that 1.2.5 changed. Read this top to bottom before anything else. The scripts record; none of them decides pass or fail. Do not write your own bring-up or website; report what is missing.

```bash
git fetch origin && git checkout origin/check/V125-shared-3 -- docs/testing/1.2.5/daemon/helpers/shared   # until it is merged
```

## What it is

```
 cluster's network $FIX_SUBNET.0/24 ($FIX_PREFIX-net)          platform's network 198.18.N.0/24 ($FIX_PREFIX-out)

   m1 .11  m2 .12  m3 .13 ...  machines                          web  .10  platform.test   (web2 .11 platform2.test)
   client .30   registry .29              fw .2 ─────── fw .2
```

- A machine is a Debian container with systemd, its own Docker, 4 CPUs and 4 GiB (`FIX_CPUS`, `FIX_MEMORY`), holding the images, the platform's test CA in its system store, the `nca` binary, and nothing else of NCA.
- The machines' default route is the firewall `fw`. It drops everything between the two networks except TCP to port 443 of `web` and `web2`, in that direction. No masquerade, so the website sees each machine's own address. No name outside `/etc/hosts` resolves on a machine, so a daemon's update check reaches nothing.
- `N` is the third octet of `FIX_SUBNET` (`FIX_OUT` overrides `198.18.N`).
- State, keys, tokens and logs are in `~/nca127/live-$FIX_PREFIX` (`FIX_WORK`), outside every clone. `api_key` is the admin key (0600). Never print or commit it.

## From an empty laptop to a deploy through the website

Run it from a script file with `bash -l`. Choose your own prefix and subnet.

```bash
export FIX_PREFIX=nca-l1 FIX_SUBNET=172.31.201 PYTHONDONTWRITEBYTECODE=1
cd ~/nca127/<clone>
S=$PWD/docs/testing/1.2.5/daemon/helpers/shared
~/nca127/bin/quiet wait
python3 -I $S/selftest.py | tail -1                      # the website does what this file says: "0 BAD"
B=~/nca127/rel/<yours>/nca                               # or the release build your task names
[ -x $B ] || ~/nca127/bin/build origin/release/1.2.5 $B

bash $S/cluster.sh up --binary $B --controllers 3 --workers 1 --token a
eval "$(bash $S/cluster.sh env)"                         # FIX_*, WEB, WEB2, NCA_FIXTURE_IMAGE

python3 - <<'PY'
import os, sys
sys.path.insert(0, os.environ["FIX_HELPERS"])
from clients import Direct, Website, via, app, deploy, wait_ready

web, direct = Website(os.environ["WEB"]), Direct.from_env()
print(direct.json("GET", "/v3/links"))                   # one link, connected
a = via(web, "a", "POST", "/v3/deploy", deploy(app("web", scale=2, domain="web.test")))
print(a["status"], a["latency_ms"], a["json"])
done = wait_ready(lambda m, p: via(web, "a", m, p), a["json"]["id"])
print(done["status"], done["json"]["state"])             # 200 ready
PY

bash $S/observe.sh $FIX_WORK/out/after
bash $S/cluster.sh down
```

`up` shows the output of `nca setup`: cluster, machine, fingerprint, API key (replaced), then `website`, `link` and `scope`. The key goes to `$FIX_WORK/api_key`.

## What the cluster does that a check has to know

From the loop (`daemon/src/link/`) at `3b5e15ad`. A row or sentence marked **(read)** is taken from that code and from `docs/api/v3.md` "Cluster links", and was **not observed** with this fixture against a cluster. The other rows were seen against release build `5b6b96b6`, before the loop changed, and the code behind them has not changed since.

| What | For a check |
|---|---|
| After a call without a new request, the next one starts 2 s after it started | A website that answers at once: a request waits up to 2 s before the cluster gets it (`latency_ms` up to 2000). A website that holds: 5 to 20 ms |
| **(read)** `wait` is 30000, or 0: in every call that only brings answers; until a call of the leader's term is answered; until the website has taken the key; after a failed call, until one is answered; and, to learn the website's clock, after that clock was set and about once an hour, at most 3 calls in a row while the answers do not tell it within 2 s (the call took longer, or no `now`) | A call with `wait` 0 is not held. A `wait` of 0 in the log is no fault |
| **(read)** The cluster learns the website's clock from `now`, to within the time the quickest calls took. A website has to put `now` into **every** answer and answer a call with `wait` 0 at once | The fixture does both. `stall_ms` waits before `now` is read: the call is long, the `now` is fresh. `transit_ms` waits after it: the answer is old on arrival |
| At most two calls at once; one until the website has taken the key, and one after a failure | `concurrent` is 1 or 2 |
| **(read)** A failed call is made again after 1, 2, 4, 8, 16, then 25 s, and never later than 30 s after it started (but at least 1 s after it failed) | A website that refused or answered with an error is called within 25 s of being well again. One that hung is called at most 30 s after the last call started; a hang that began during a held call takes that call's 40 s and 1 s. Start the clock of a record where the record says, not at the first call |
| **(read)** A call is given up after 40 s, one that asks for requests with `wait` 0 after 25 s (and every `wait` 0 call while the link is `failing`), the `check` call after 10 s, connecting after 5 s. A website's answer may be 8 MiB | `stall_ms=45000` fails every call (the `check` call from 10000 on). From 25000 to 40000, on a website that answers at once, only the `wait` 0 calls that ask for requests fail, so a connected link may stay connected until the next one, and then fails for as long as the switch is on. `pad_bytes` of 9 MiB fails; 7 MiB passes |
| **(read)** `413` to a call with answers is not a failure: the next call brings at most half as many bytes of answers, that size is **kept for 10 minutes**, then twice that is tried, and so on up to 8 MiB. A `wait` 0 call that asks for requests brings at most 1 MiB. An answer that is refused alone becomes an error with status `413`, code `invalid`: about its size only, the request was carried out | The link stays `connected`. `status=413` mostly hits a call without answers, which is a failure (`failing`, "answered 413"): use `arm("too_large")`. Under `max_call_bytes`, once the size that fits is found no call is refused for 10 minutes. One `arm("too_large")` on a call with one small answer leaves a size so small that each call brings one answer, for tens of minutes. A new leader or a restarted daemon starts at 8 MiB (`cluster.sh daemon $(cluster.sh caller a) restart`) |
| A write without an `Idempotency-Key` gets `<link id>-<request id>` | The website does not see it. A request given again makes no second change and answers the first result. `headers={"Idempotency-Key": ...}` replaces it |
| **(read)** A request starts only while the website's clock, taken as high as the cluster's knowledge allows plus 1 s, is before `before`; checked before every try. Otherwise `503 unavailable`, unless it was carried out before (then the first result). `before` more than 23 h after `now`: `400 invalid` | Two texts: "the time in which this request could start (`before`) **had passed**: it was not carried out" and "... **may have passed**: it was not carried out. The website's clock is only known to within N s here, ...". Match `it was not carried out`, not `had passed`. The leader's journal has the text at info level with `link=` and `request=`. `left_ms` of 1000 or less is never carried out; give a request that is to run much more than its way to the cluster |
| It reads `name` from the `check` call only | `set(name=)` changes nothing on a link that exists |
| `given` in a result is how often the website sent the request | Two calls that cross give 2 although the cluster ran it once. Count writes in the cluster (a secret's `version`, the events), not in `given` |
| **(read)** A change of leader drops the calls. The new leader starts with `wait` 0, with no knowledge of the website's clock and the full answer size, and commits the link's state after its first call whatever it is | It happens without a fault when the laptop is busy (seen at load 10). Until the new leader's first call ends (up to 25 s with a website that hangs), `nca link list` shows what the old one committed. A request with little time left can get "may have passed". `peer` in the log and `cluster.sh leader` show it |
| `nca link remove` | The held call is closed about 0.2 s after the command returns (`client_gone`); no later call |

## cluster.sh

The header of the file lists every command. What to know beyond it:

| Command | Note |
|---|---|
| `up` | 3 controllers and 1 worker by default. `nca setup` on `m1` gets no option (name: the website's with a token, else `m1`; address: the default route's, `.11:7400`). The joins pass `--advertise`. `--ingress "m4"` is the default (the first worker); `m1` is an ingress machine too |
| `up -- --name x` | What follows `--` goes to `nca setup` |
| `machines 3 --binary F` | Bare machines, nothing set up: VSET-001, VLINK-001 and the older records that test `nca setup` itself. `--mode hold` starts the website in that mode |
| `setup mN --token LABEL` | Makes the token `LABEL` on the website (or takes the existing one, so the same command again uses the same token), runs `nca setup <token>`, prints exit code, seconds, load and the output with credentials replaced. The raw output is `$FIX_WORK/setup-mN.out`; the admin key goes to `api_key` (m1) or `api_key.mN`. The exit code is `nca`'s. `MX_TIMEOUT` (180 s) kills a hanging command |
| `join mN [--role controller] [--label k=v] [-- --ingress]` | Invites on `m1` (`--peer`), joins with `--advertise` |
| `link LABEL [--scope read] [--web web2]` | `POST /v3/links` with the admin key, for example five links of five scopes (VLINK-003). For "`nca setup` with a token of a second website" (VLINK-001 (6)) use `setup m1 --token b --web web2`. Either command starts `web2` when it is not up |
| `mx m1 nca link list`, `cli m1 ...` | A command on a machine; `cli` is `nca --json` |
| `fw cut web`, `fw restore web` | The platform's host is disconnected: packets are dropped, no connection is closed |
| `fw delay 25`, `fw delay off` | netem on both sides of the firewall: 25 ms each way between cluster and platform only |
| `fw capture start n1` ... `fw capture stop`, `fw flows n1` | Capture at the firewall. `flows` gives connections per direction, which were accepted, anything from inside to another address than the platform's, and the SYN times to the platform per machine (the pauses between attempts) |
| `fw rules` | The rules with their drop counters |
| `daemon mN kill` | `kill -9` of the daemon; systemd starts it again |
| `isolate mN` | Loses its network without closing a connection; `mx` still works. `stop`, `kill`, `start` are the machine itself |
| `cut m1 m2 m3` | `m1` drops all packets to and from `m2` and `m3`, not those to the platform (VLINK-004 (3)) |
| `hide mN wg` | The missing `wg` program; `unhide` puts it back |
| `residue mN` | "No unit, no data directory, no container" as facts, plus Docker networks, nft tables and links |
| `databases mN DIR` | `state.db` and its siblings, for the byte search |
| `leader`, `caller LABEL` | The raft leader; the machine whose call the website saw last. The record's "daemon that calls the platform" is `caller` |
| `load start app requests --url http://172.31.201.14/ --host web.test --rate 10` | The request client of the 1.2.4 fixture, inside the cluster's network. `load stop` prints the summary; lines in `$FIX_WORK/out/app.jsonl` |

`add` adds a bare machine to a running fixture (a clean machine for a restore, VSET-001 (5)).

## The website

`website.py` serves the one route, HTTPS on 443, `Connection: close` on every answer. By default it answers at once; `mode="hold"` holds a call up to its `wait`. A token's code is bound to the first key it comes with; that code with another key, a check of a bound code, an unknown key or no key get `401`.

From a check, on the WSL host (`from website import Website`, or through `clients`):

| Call | Result |
|---|---|
| `web.token(label, scope="admin", workloads=None, url=None, code=None)` | The `ncal_` token. `url` and `code` make a token that points elsewhere (a host that cannot be reached) |
| `web.request(label, method, path, body=None, headers=None, left_ms=300000, timeout=60)` | Queue and wait: `answered`, `status`, `headers`, `body` (text), `latency_ms` (queued to answer arrived), `count` (answers received), `differs`, `given` |
| `web.queue(...)`, `web.wait(id, timeout)`, `web.result(id)`, `web.results(label)` | The same in steps |
| `web.queue_many(label, [{"method", "path", "body"?, "headers"?, "left_ms"?}, ...])` | One answer carries all of them (VLINK-002 (5)) |
| `web.again(id)` | Give it once more, answered or running or not |
| `web.feed(label, [templates], left_ms=, pause_ms=0)`, `web.feed_stop(label)` | Always one request waiting; the next goes out with the answer to the call that brought the answer |
| `web.set(label=None, **switches)`, `web.arm(kind, count=1, value=None, label=None)`, `web.cert(which)`, `web.revoke(label)`, `web.stop()`, `web.start()`, `web.reset()` | Faults, below |
| `web.state()` | Per link: bound, `key_sha256`, calls, checks, `inflight`, `last_peer` (of the last call that was no check and carried the link's key), `first_ok_ms`, pending ids; `hits` (every armed fault applied), `violations` |
| `web.mark()`, `web.calls(since=mark["seq"], label=, last=)` | The calls that arrived after a point, those still held or stalled included (`open`: true) |
| `web.probe_start(["172.31.201.11:80", ...], interval=1.0)`, `web.probe_stop()` | Connections from the platform's host: counts of connected, refused, timeout |

Shell: `cluster.sh web ctl web set status=500`, `... ctl web state`.

The log (`$FIX_WORK/web/web/calls.jsonl`, one line per call, written when it ends): `seq`, `t` (arrival, Unix ms), `end_t` (when the website was done with it: compare with `t` for how long the cluster waited), `mono_ms`, `peer`, `kind` (`check`, `link`, `tls_failed`, `other_route`, `not_json`, `unreadable`), `link`, `key_sha256`, `key_len`, `has_code`, `fields`, `cluster_id`, `version`, `wait`, `running`, `answers` (id, status, headers, body cut to 2,000 characters, `body_len`, `body_sha256`), `concurrent` (calls of the link in flight), `held_ms`, `stalled_ms`, `transit_ms`, `client_gone`, `refused`, `fault`, `bound`, `mentions_token`, `mentions_code_elsewhere`, `user_agent`, `daemon_version` (the header `X-NCA-Daemon-Version`), `sent` (status, request ids, `now`, `before`, bytes, `extra`, time). No key, code or token is ever in it; join tokens and API keys inside answers are replaced there (`web.result` has them whole).

### Switches and the record sentences they serve

| Switch | Record sentence |
|---|---|
| default (`mode="at_once"`, no connection kept) | VLINK-001 "a test website with the one route, which answers every call at once, keeps no connection open"; VLINK-007 (1) "The website answers at once" |
| `set(mode="hold")`, `hold_max_ms` (30000) | VLINK-007 (2) "The website holds calls open"; (3) "the first kind of website receives at most 150 calls and the second at most 12" (count `calls(since=mark)`) |
| key binding (always) | VLINK-001 "accepts a token again only with the key it first came with"; (5) "The same token with another key is refused by the website" (`website.cluster_call`, below) |
| `has_code`, `mentions_token`, `mentions_code_elsewhere` (log) | VLINK-001 (5) "After the first answer to the cluster's own key, no call carries the token" (`state()["links"][l]["first_ok_ms"]`, the first answer the cluster could read: not one dropped, cut, unreadable or too large; then `has_code` of later calls) |
| `stop()`, `start()` | VLINK-001 (1) "a stopped website"; VLINK-005 (3) "the website is stopped for 10 minutes" |
| `cert("wrong_host")`, also `cert("untrusted")` | VLINK-001 (1) "a certificate for another host" |
| `set(refuse_code=True)` | VLINK-001 (1) "a refused token" |
| `set(check_delay_ms=7000)` | VLINK-001 (7) "`nca setup` is killed right after the cluster was created": the check call of `POST /v3/links` is held, which gives the time to kill the command (`mx m1 pkill -f "nca setup"`) once the cluster exists. The first check call, before the cluster, is late too. Stay under 10 s: a check call gives up then |
| `token()` twice on `web`, or `web2` | VLINK-001 (6) "`nca setup` with a token of a second website adds a second link" |
| `probe_start` | VLINK-001 (4) "From the platform's host, connections to ports 80, 443 and 7400 of each machine fail throughout" |
| `queue`, `queue_many` | VLINK-001 (2) "a `GET /v3/info` given to the cluster by the website"; VLINK-002 (1) to (5) |
| `queue(..., "?follow=true")`, any path | VLINK-002 (3) "A log read with `follow` is refused with `400`, and a log read of more than 4 MiB returns the error"; VLINK-003 (3) "`/v3/local/backup` written with `..`, a double slash and an encoded slash" (the path is sent verbatim) |
| `headers=` of a request | VLINK-003 (3) "a deploy is sent with the cluster's own admin key in `Authorization`, with forged identity headers" |
| `set(label, extra={"scope": "admin"})` | VLINK-003 (3) "The website answers a call of the `read` link with the scope `admin` in it" |
| `feed` | VLINK-004 (1) "changes the scale of app A through the link as fast as answers come back"; VLINK-005 "has a `GET /v3/apps` waiting for the cluster at all times" |
| `cluster.sh fw cut web` (a fault of the host, not of the website) | VLINK-004 (2) "the website's host is disconnected before the removal and comes back 60 s after it" |
| `calls(since=)` | VLINK-004 (1) to (4) "the website receives no call", "never hears from the cluster again"; T is `mark()["t"]` when `nca link remove` returns |
| `set(status=500)`, `set(status=401)` | VLINK-005 (4) "the website answers `500` for 2 minutes and then `401` for 2 minutes" |
| `set(refuse_key=True)`, `revoke(label)` | VLINK-005 "While it is broken, `nca link list` gives the reason in words, a refused key included" |
| `set(max_call_bytes=N)`, `arm("too_large")` | Plan section 3 "`413` means the answers were too large"; VLINK-002 "replaced by an error that says to ask for less" |
| `set(pad_bytes=)`, `set(garbage=)`, `set(close=True)`, `set(stall_ms=45000)`, `set(status=302)` | VLINK-005 "When the platform is down or answers with an error, for any length of time, the cluster keeps trying": an answer over 8 MiB, one that is no JSON, a closed connection, a call past its limit (25 or 40 s), a redirect |
| `arm("drop_requests", n)` | VLINK-006 "the connection is cut before the cluster got the requests" |
| `arm("drop_answers", n)`, `arm("lose_ack", n)` | VLINK-006 "between the commit and the answer": the answers never reach the website (`drop_answers`), or reach it and the cluster gets no `200` (`lose_ack`, the repeat is counted in `count`) |
| `arm("half_response", n)` | VLINK-006 "or in the middle of the answer" |
| redelivery (always), `again(id)` (the repeat of an answered one gets `count` 2), `set(give_running=True)` | VLINK-006 "gives each one again until it has an answer", "however often it is given that request" |
| `queue(..., left_ms=-1000)` | VLINK-006 "20 deploys whose time has passed: each is answered `503`" |
| `set(clock_offset_ms=600000)`, then `left_ms=30000` | VLINK-006 "with the cluster's clock 10 minutes behind the website's ... a deploy with 30 s left is carried out". Containers share the host's clock, so the website's clock is put ahead; only the difference is seen |
| `set(clock_offset_ms=±3600000)` | VLINK-006 "The time is read against the platform's clock, not the cluster's" |
| `set(transit_ms=20000)`, then `left_ms=5000` | VLINK-006 "A request whose time has passed is not carried out and is answered `503 unavailable`", when the time passes while the answer is on its way (example below) |
| `result()["latency_ms"]`, `cluster.sh fw delay 25` | VLINK-007 "The time runs from the moment the website has the request to the arrival of its answer", "a delay of 25 ms each way" |

Faults of machines, not of the website (VLINK-005):

| Sentence | Command |
|---|---|
| (1) "`kill -9` of the daemon that calls the platform" | `cluster.sh daemon $(cluster.sh caller a) kill` |
| (2) "that machine loses its network without closing a connection" | `cluster.sh isolate $(cluster.sh caller a)` |
| (3) "the capture shows pauses between attempts of 1 s to 31 s" | `fw capture start`, `web.stop()`, ..., `fw flows`: `syn_times_to_platform` (SYNs to port 443, per machine) |
| (5) "the three controllers are restarted at once" | `for m in m1 m2 m3; do bash $S/cluster.sh daemon $m restart & done; wait` |

With a website that holds calls (`mode="hold"`):

- `status`, `refuse_key`, `close`, `revoke` and `stop()` end a held call at once. `garbage`, `pad_bytes`, `stall_ms` and `transit_ms` apply when it is answered, `max_call_bytes` and `refuse_code` to the next call: queue a request to end the held one.
- `arm("status")`, `arm("close")` fit the next call to arrive, which may be up to 30 s away.
- An answer that is already waiting under `stall_ms` or `transit_ms` stays delayed after the switch is off; **(read)** the cluster gives the call up 40 s after it started it, or 25 s for a `wait` 0 call that asks for requests. The same in the other kind.
- `again(id)` of an answered request goes to a call made 500 ms or more after the answer, and a held call is ended for it. Sent in an older call, the cluster would take it for two calls that crossed and drop it.
- The call that carries a request to the cluster usually arrived before the request was queued, so `calls(since=mark)` does not have it.

`arm` faults apply to the next `count` calls they fit, once each, in the order armed; `state()["hits"]` lists each with the ids of the requests or answers it hit, so "each of the three cut points was hit at least once" is counted there.

### An answer that is slow on its way (`transit_ms`)

`stall_ms` waits and then reads the clock, so its answer says the right time when it arrives. `transit_ms` reads the clock (`now`, and the `before` the request got when it was queued) and then waits, as a network or a proxy that holds an answer up does. In the call log `sent.t - sent.now` is the delay (with `clock_offset_ms` 0), and the entry has `transit_ms`. It applies to every `200`, the answer to a `check` call and to a call that only brings answers included.

```python
web.set(transit_ms=20000)                                # `now` is written, the answer arrives 20 s later
late = via(web, "a", "POST", "/v3/deploy", deploy(app("web", stamp="old", domain="web.test")), left_ms=5000)
web.set(transit_ms=0)
print(late["status"], late["body"])                      # (read) 503 ... (`before`) had passed: it was not carried out
```

The website behaviour was tried by `selftest.py`; this example was **not run** against a cluster. A request given in a delayed answer counts as `given` only once it was sent. Check in the log that the delayed answer's `sent.now` is below the request's `before`: only then did the time pass on the way. Keep the delay at 20000 or less, under the 25 s of a `wait` 0 call: a longer one can fail the call instead of delaying it, and then the request does not count as given. With a website that holds calls the hold and the delay add up against 40 s: `set(hold_max_ms=5000)` first, wait a second (a call held longer than that ends at once), then set `transit_ms`. With requests flowing (`feed`), a second call (one bringing answers) may be given the same request.

"The same token with another key" (VLINK-001 (5)):

```python
from website import cluster_call
code = open(os.environ["FIX_WORK"] + "/web/web/secrets/a.code").read()
status, _ = cluster_call(web.state()["url"], {"code": code, "cluster_id": "x", "version": "x", "wait": 0,
                         "running": [], "answers": []}, key="A" * 43,
                         connect=("198.18.201.10", 443), cafile=os.environ["FIX_WORK"] + "/pki/ca.crt")   # 401
```

### In-process (VLINK-006)

The website runs on the host without Docker. One process serves any number of links, or start one per seed with its own ports.

```bash
python3 -I website.py pki $D/pki
python3 -I website.py serve --state $D/state --certs $D/pki --url https://127.0.0.1:18443/link \
    --listen 127.0.0.1:18443 --control 127.0.0.1:18444 &
```

The cluster under test needs `allow_loopback_webhooks` and `extra_webhook_roots = [$D/pki/ca.crt]` in its `NodeConfig`, and a port other than 7400 and 2019. The control API is `POST /` with `{"op": "...", ...}` and answers `{"ok": ...}`, so a Rust harness can call it too.

## clients.py

`Direct.from_env()`: `request(method, path, body, headers, endpoint=)` gives `status`, `headers`, `body`, `json`; `json()` raises on 3xx and above; `revision()` and `events()` (VLINK-003 (2): "the cluster revision and the last event cursor are the same before and after"). `via(web, label, method, path, body, headers)` gives the same shape through the link (VLINK-002 (1)). `app`, `job`, `deploy`, `wait_ready` build the declarations with this clone's SDK.

`python3 clients.py scan FILE_OR_DIR...` counts every code, link key (text, raw bytes, hex, base64) and token of the websites in files: journals (`observe.sh`), `events.json`, a copy of `state.db` (`cluster.sh databases`), command output (VLINK-001 (5)). It prints counts, never a value. Add the admin key with `scan(..., extra={"admin": ...})`. Run it before `down`, which deletes the secrets. Check that it can find something: a search of `$FIX_WORK/web/web/secrets` itself must hit.

## observe.sh

`observe.sh OUTDIR [--since UNIX_SECONDS]`: per machine facts, listening sockets, containers, journal and audit lines; the events; the websites' logs. VLINK-001 (4) "the listening sockets of every machine are those of a cluster of the same build without a link": snapshot before the link and after, compare `mN.listening.txt`.

## What was proven

Against release build `5b6b96b6` on 2026-12-22, 3 controllers and 1 worker: the worked example above; the admin key taken from the output of `nca setup <token>`; two `check` calls, then calls with a 43-character key, the code in the first only, no violation; `GET /v3/info` through the link `200` and the link `connected`; 5 s of `feed` with every request answered once. Every switch and armed fault once in both kinds of website; `cluster.sh setup` with a token (again on `m1`, a second website from `m2`, refused on the worker); `POST /v3/links` with each refusal; removal during a held call; probe; search of journals, events, databases and logs for the secrets; `kill -9` and `isolate` of the machine that calls; the self-test inside the website's container.

Changed after that run: the loop (PR #634). The rows and sentences marked **(read)** above follow the code at `3b5e15ad`; `transit_ms` was tried by `selftest.py` against the website alone.

Not proven against a cluster: `transit_ms`, `clients.py flows` on a capture of a linked cluster, `load` through a link, `fw cut` and `fw delay` with a linked cluster, the in-process website with a Rust harness.

If the website refuses or misreads something the cluster sends, find out which side follows `plans/1.2.5` section 3 and `docs/api/v3.md`: `selftest.py` says what the website does, and a difference between the two texts and either side goes to the orchestrator.

Choices made where section 3 says nothing: a `check` call is answered `{"name", "now", "requests": []}`; a check of a code that is already bound is `401`; `name` is in every answer; a request's `headers` is always there and `body` only when the request has one; a `body` given as text is sent as a JSON string. A call with the bound key may carry its code again (a lost answer).

Do not run `selftest.py --control` against a website a cluster is linked to: the cluster's calls would take the armed faults. Use `web2` before anything is linked to it.

## Control builds

A control is the build under test plus a patch, never an edit of an implementer's tree:

```bash
git -C ~/nca127/<clone> diff > helpers/<ID>/control.patch     # edit product files, save the diff, git checkout them
~/nca127/bin/build origin/release/1.2.5 ~/nca127/rel/<yours>/nca-control helpers/<ID>/control.patch
```

The ref must be pushed. `build` waits for `quiet` and queues behind one lock. Then `up --binary ~/nca127/rel/<yours>/nca-control`.

## The older records

`cluster.sh machines N --binary F` gives bare machines with Docker, the images and the binary; `setup m1` without `--token` is plain `nca setup` (COR-001, COR-007, IDM-001, PERF-001). COR-004 (missing prerequisites): `hide m1 wg` and the like. EDGE-003: `setup m2 -- --name x` on a joined machine, `join` again. REC-002: `docker cp` another binary over `/usr/local/bin/nca`, `cli m1 restart`. SEC-020: add your own nft rules with `mx` before `setup`, compare `mx m1 nft list ruleset` after. The fixture itself puts into a machine: the nft tables `fix_isolate` and `fix_cut` only while you use them, the unit `fix-route.service`, and the CA.

## Traps

- Run scripts from a file with `bash -l`. `mx` passes stdin on: in a script piped into `bash` it swallows the rest.
- `bash -c '...'` through `wsl.exe` expands `$?` and `$x` too early. Script files do not.
- Website addresses: `198.18.N.10:8080` is the control API, reachable from the host and not from the cluster. Python's `urllib` with a proxy in the environment would use it; `Website` does not.
- `up` moves an earlier run's `out`, `web` and `cap` to `$FIX_WORK/prev-*`, so token labels start new. Labels are unique per website until it is restarted.
- A check call of a used code is `401`. So `setup` on a second bare machine with the same label fails at the check, as a real website would refuse it.
- A link's code is bound to a key only once the loop's first call arrives. Before that, `check` calls of that code pass.
- `listening` shows protocol, address and process. Containerd of each machine listens on a random loopback port (it differs after a restart), so compare two snapshots with that line's port left out. Docker's resolver shows as `127.0.0.11:*`.
- The capture at the firewall sees only what passes between the two networks, not the traffic among the machines.
- `docker restart` of a website container loses its route to the cluster's network and its state. Use `web.stop()` / `web.start()` or `fw cut`.
- The call log file (`calls.jsonl`, and the copy `observe.sh` takes) has a call only once it ended; `web.calls()` has the open ones too.
- `clients.Direct` gives up connecting to a machine after 3 s and tries the next: with `isolate` a request can take that much longer.
- `nca setup` with the token a linked cluster already has makes no `check` call and ends `0` while the link is `connected`; **(read)** while it is `failing` it waits 30 s for it and ends `1`. On a worker it ends `1` (`forbidden`).
- A stopped website refuses connections; `fw cut web` lets them time out. Which one a record means is yours to say in `EXPECTED.md`.
- `isolate` of a controller also cuts it from the platform. `cut` does not.
- A rolling update holds a new pod healthy for 10 s before the old one goes, so a changed deploy of an app is ready after about 13 s.
- A pod address answers from a machine that has a pod or is an ingress. Ask the app through an ingress machine's port 80 with the `Host` header; choose an ingress your scenario does not stop.
- Every machine of every tester loads its images from your own `$FIX_WORK/images.tar`. Extra images: `FIX_IMAGES="python:3.11-alpine"` before `up` (they must be on the host).
- The admin key is printed by `nca setup` itself; `cluster.sh setup` replaces it in what it shows. Do not `set -x`.
