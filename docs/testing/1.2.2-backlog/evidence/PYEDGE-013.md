# PYEDGE-013: endpoint strings are parsed and refused by fixed rules

Python SDK 1.2.2 (admin API v3), `sdk/python/src`, parent commit `2a1f72c6038c366eff82e6f3970011df6092cef3` of branch `bl/PYEDGE-013` (the helpers and this note are committed on top of it; no product file changed). The sha256 over the relative names and bytes of all `*.py` files of `sdk/python/src/nabedra_container_apps` is `b5d23a0006060545312509ed4b9899a9067f77a9f1ad0f8ab25767c2a12a3543`. Python 3.14.4 (strict X.509 verification is on), OpenSSL 3.5.5, WSL Ubuntu. No 1.1 name in the record needed translating (`Cluster`, `ValidationError`, `cluster.endpoint` are unchanged); the reading table was not used.

## How it was run

`bash docs/testing/1.2.2-backlog/helpers/PYEDGE-013/run.sh` runs `helpers/PYEDGE-013/check.py` once on the SDK of this clone and once on a patched copy, and writes the logs to `evidence/assets/PYEDGE-013/` (`run.log`, `table.tsv`, `first-requests.tsv`, and the same three under `control/`). Each run happened once. The scripted endpoint is `helpers/shared/endpoint.py` (self-check: `python3 endpoint.py`, which passed).

## The scripted endpoint

TLS server on 127.0.0.1 with a leaf certificate issued by a fresh test CA (made with the `openssl` command line, SAN: `cluster.example.com`, `192.168.1.10`, `fd00::a`, 127.0.0.1, ::1, localhost). The API key is a valid `nca_v1` key made by `sdk/python/tests/support/keys.py` loaded unmodified from its path (it matches the 1.2.2 key format); `pki.py` was not reused because its leaves have a fixed SAN. `GET /v3/info` answers `{cluster_id, daemon_version "1.2.2", api_version 3}` and the cluster header, so `Cluster` connects. Every request is logged with method, target, headers, exact body bytes, time, connection number and TLS server name. The existing 1.2.0 `pyv005_peer.py` was not used: it has no per-request script, byte cut, stall or stream.

## Observations

Table: 40 inputs, 18 accepted and 22 refused (`assets/PYEDGE-013/table.tsv`). The expectations were written from the record's list of forms, not from the SDK code.

1. Accepted: 18 of 18 gave the expected origin. Forms: `https://h` (443), `https://h:7400`, `192.168.1.10:7400`, bare host, bare IPv4 (7400), `[::1]` and `[::1]:7400` (7400), `https://[::1]` (443), `https://[::1]:7400`, a trailing `/` on four spellings, upper-case host (`CLUSTER.EXAMPLE.COM`, `https://Cluster.Example.COM:7400`, `https://[FD00::A]:7400` gives `https://[fd00::a]:7400`), ports 1 and 65535.
2. Refused: 22 of 22 raised `ValidationError`: `http://` (2), `ftp://`, `ws://`, `tcp://`, userinfo (3: with scheme, without scheme, on an IPv6 host), query, fragment, path `/api`, empty string, `" "`, an inner space, missing host `https://:7400`, ports 0, 65536, `abc`, `-1`, and `None`, `7400`, `b"https://..."`. Each message contained a word of its rule (`https`/`scheme`, `user information`, `query`, `fragment`, `path`, `empty`, `whitespace`, `host`, `port`, `string`); the words were fixed in `check.py` before the run.
3. Audit hook (`sys.addaudithook`, counting every `socket.*` event): 0 events across the 22 refusals, and also 0 across the 18 accepted constructions. The scripted server was created but not started during this phase, so no server thread could add events. The hook is not dead: while the 18 first requests ran it counted 90 `socket.*` events.
4. Userinfo: the passwords `hunter2xyz` and `s3cr3t-pw` and the user names `svc-acct` and `admin` appear in none of `str(error)`, `repr(error)` and the formatted traceback of the three userinfo cases. The message is `endpoint must not contain user information`.
5. Equal spellings: 18 inputs fall into 8 endpoints; the groups of more than one spelling are `https://cluster.example.com:7400` (6 spellings), `https://cluster.example.com:443` (3), `https://[::1]:7400` (3) and `https://192.168.1.10:7400` (2). In each group every `cluster.endpoint` was identical and equal to the expected origin.
6. First request: for each of the 18 accepted inputs a new `Cluster` made one call (`cluster.status()`), and the scripted endpoint's first logged request was `GET /v3/info`, with `Host` equal to the stated host and port (bracketed for IPv6, e.g. `[fd00::a]:7400`) and, for names, TLS server name equal to the lower-case host (IP literals send none). The endpoint saw 2 requests each (`/v3/info`, `/v3/cluster/status`), 0 connections failed before a request, and the TLS handshake verified the test CA and the SAN of that name or address. `first-requests.tsv` lists the values per row.

How the host and port were pinned, since the machine cannot listen on `cluster.example.com:443` or `192.168.1.10`: `Endpoint.redirect(host, port)` replaces `socket.getaddrinfo` inside the test process only for the duration of one call. The exact pair (host, port) resolves to the endpoint's 127.0.0.1 listener (an ephemeral port); every other pair fails with `gaierror`. All lookups are recorded and for every row the set of pairs the SDK asked for was exactly `{(stated host, stated port)}`. So the port 443 case is a port mapping, and names and IP addresses are a hosts override, and what the endpoint itself observes of the stated host and port is the `Host` header and the TLS server name; the TCP connection really goes to the loopback listener. Two extra rows outside the 40 used no patching: `127.0.0.1:<port>` and `localhost:<port>` reached the endpoint with `Host` equal to the same text.

## Negative control

`run.sh` copies `sdk/python/src` to a temporary directory and replaces, in `_transport.py::parse_endpoint`, `raise _bad_endpoint("must use https://; plain HTTP is never allowed")` by `scheme = "https"` (the diff is at the top of `assets/PYEDGE-013/control/run.log`), so `http://` is accepted as `https://`. The same `check.py` on that copy (package tree sha256 `bb9526869111be098e40b8150fe589ecd3e80b872b7cd039adafa7c6b266cef6`) exited 1 with two failures: `FAIL R1 'http://cluster.example.com': accepted, expected ValidationError` and `FAIL R2 'http://192.168.1.10:7400': accepted, expected ValidationError`. The real package exited 0 with `PASS: 0 failures`.

## Not observed, and limits

- The record does not name a rule text, so "the message names the rule" was checked against my keyword lists, not an official wording.
- The stated host and port reach the endpoint through the patched resolver and a loopback listener; the cluster was never reached on port 443 or on an address in 192.168.1.0/24 by the network. IPv6 was observed with the mapping only (the listener is IPv4).
- One Python version (3.14.4) only. Other spellings that the SDK may accept or refuse (upper-case scheme, `0x` or leading-zero IP forms, IPv6 zones, non-ASCII host names, trailing dot) are not in the record and are not tested.
- In `first-requests.tsv` the column `stated_host_port` prints an IPv6 host without brackets (`::1:7400`); the `Host` column holds the bracketed form.

No product defect was found.
