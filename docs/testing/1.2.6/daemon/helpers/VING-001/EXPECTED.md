# VING-001: what is observed and what counts as true

Written and committed before the first counted run. `aws.sh` runs `run.sh`; its exit code is the result.

## Setup

Three one-machine clusters (containers with systemd) on one Docker network: `ref` (1.2.5 as finished, `5deee38c`),
`product`, `control` (both 1.2.6). The run stops unless `ref` serves with Caddy and the other two with `nca-ingress`. Each
runs the same echo image ([echo.py](echo.py)) as the apps `root`, `api`, `deep`, `special` (one pod each), `stopped`
(stopped after its deploy) and `notready` (nothing listens on its port), with the same routes and the same uploaded
certificate, and with automatic updates off. The set ([cases.py](cases.py)) is sent to all three at once, one request
(or one pipelined connection) at a time on each side. The same client address reaches all three.

The echo app logs the exact bytes of every head it gets, and each body with its framing, length, hash and trailers.
After each case a marker request goes to each of the four pods; what a pod logged before its marker belongs to the case.

The set: 505 HTTP/1.1 requests as raw bytes, sent in clear and (all but the port-80 ones) over TLS; 131 HTTP/2 requests
written frame by frame; 16 TLS handshakes; 6 requests that test a time limit.

## Sentences

| Pass criteria | How it is observed | True when |
|---|---|---|
| "One set of at least 150 raw requests, fixed before the first run" | `cases.py`, its commit | It is not changed after the first counted run |
| (1) "For every request status, headers and body are equal, or the difference is listed in section 7" | Status, every header (interim answers too), trailers, body length and hash, a WebSocket's bytes, whether a stream arrived in pieces, TLS version, ALPN and certificate of each handshake; for the time limits also when the connection ended (10 % or 5 s) | No difference between `ref` and `product` beyond the table below |
| (2) "What the pod received is equal but for the same list" | For each case: which pods, how many requests (tries), request line, headers, framing, body length and hash, trailers, whether complete | The same |
| (3) "No hostile request reaches the pod" | Cases marked `hostile` in `cases.py`; and every head the pods got during the mutated run is checked by a strict reader in the echo app | No pod of `product` logged any byte of a hostile case. No malformed head in the mutated run |
| (4) "100,000 mutated requests from a seeded generator crash or stop nothing: a control request after each 1,000 answers `200`" | [fuzz.py](fuzz.py), seed 1001, to `product`: HTTP/1.1 in clear 60 %, over TLS 20 %, HTTP/2 20 %. After each 1,000 one control request of each kind. The processes named `nca` (the daemon and `nca ingress`), `caddy`, `coredns` before and after; the journal | 100,000 sent, all 300 control requests `200`, the same processes (same PIDs), no panic |
| Negative control "a build that matches paths without the segment rule fails (1)" | `control`: the same build with `control-segment.patch` (`ingress/path.rs`, a route covers every path that starts with it). The path cases whose statuses differ from `ref` | At least one, `/apix` among them |

## Readings applied by this check

| Text | Reading |
|---|---|
| "headers ... are equal" | Names with their spelling and values are equal. The order of fields with different names is not compared (RFC 9110 5.3: it says nothing); of one name it is. `Date` must be there, its value is not compared. The reason phrase is not the status |
| "What the pod received is equal" | Decoded content is compared, not where the chunks are cut: that depends on how TCP split the bytes, also between two runs of one build |
| "No hostile request reaches the pod", for a fault that is only in the body (bad chunk, wrong length) | A proxy that streams has forwarded the head before it can see the fault. It "reaches" when a pod got the request as complete |
| "status ... equal" for HTTP/2 protocol errors | `RST_STREAM`, `GOAWAY` and a closed connection are all "refused"; the error code is no status |
| (3) "No hostile request reaches the pod" against (1) "equal ... or listed". **Record**: "A request whose length is ambiguous, whose `Host` is missing or malformed or whose headers are too large never reaches a pod." **Section 7** names only some such requests, and 1.2.5 forwards others (two `Content-Length` or two `Host` over HTTP/2, `chunked` in HTTP/1.0) | For a case marked `hostile` that 1.2.5 forwards, a refusal (400, 414, 431, 501, 505, reset) with nothing at a pod holds (1) and (2) too. The stricter sentence wins: security. Counted in a NOTE |
| (1) where 1.2.5 itself answers either way (`body-early-refuse`: the pod's `413` or `502`) | Either status |
| (1) where 1.2.5 differs from itself between two sides of one run | `chunk-unfinished`: any of 200, 400, 502. `resp-chunked-0`: without the framing headers |
| Whether the server closed the connection | Reported as a NOTE, not counted. Pipelined and kept-alive cases count by the answers they get |

## Differences section 7 allows, and where the check applies them

| Line of section 7 | Applied to |
|---|---|
| "Answers no longer carry `Server: Caddy` and `Via`" | Every answer, 1xx too: exactly these values are dropped from `ref`. A pod's own `Server` and `Via` must still arrive |
| "No HTTP/3 ... Answers tell them to forget Caddy's old offer" | Over TLS: `Alt-Svc: h3=":443"; ma=2592000` in `ref`, `Alt-Svc: clear` in `product` |
| "Requests to a pod no longer carry `Via`, or an `Accept-Encoding: gzip` that the client never sent" | Every pod request |
| "An answer without a `Content-Type` stays without one" | `pod-noct`, `pod-head-noct` |
| "Broken requests are refused with `400` ...: a length together with `chunked`, bare line feeds, a folded header, a bad port in `Host`, a malformed chunk" | `h-cl-then-te`, `h-te-then-cl`, `h-te-cl0`, `h-te-cl-cl`, `h-smuggle-clte`, `h-lf-*`, `h-fold`, `h-fold-tab`, `h-fold-te`, `h-host-badport`, `h-host-neg-port`, `h-host-two-colons`, `h-chunk-*`: one `400`, and no pod gets it |
| "bare line feeds", between two requests | `lf-after-post`: the second request may get `400` and reach no pod |
| "(`505` for an unknown HTTP version)" | `http12`, `http20-text`, `http30-text` |
| "`CONNECT` gets `405`" | `connect*` |
| "a target over 64 KiB `414`" | `target-70k`, `query-70k` |
| "more than 1,000 headers `431`" | `headers-1001`, `headers-5000` |
| "`103 Early Hints` from a pod isn't passed on" | `pod-early103` |
| "Trailers of an answer reach an HTTP/1.1 client only if it asks for them" | `pod-trailer`, `pod-trailer2` |
| "Trailers of a request are now passed on" | `trailer-*`, `trailers-request`. Never for a trailer named like a forwarding header (`_` read as `-`), `Host`, `Content-Length` or `Transfer-Encoding`: a pod that gets one is a difference of (2) |

Anything else is a FAIL. `differences-product.txt` lists every one.

## Where a difference is expected and no line of section 7 allows it

Seen in what 1.2.5 answered, set beside the designs of 1.2.6. Unless the product does what 1.2.5 does, or section 7
gains a line, each of these is a FAIL.

| 1.2.5 does | Cases | The design of 1.2.6 |
|---|---|---|
| Its own refusals carry a text (`400 Bad Request: ...`, `501 Unsupported transfer encoding`, `431 Request Header Fields Too Large`, over HTTP/2 `request header "..." is not valid in HTTP/2`), `Content-Type` and `Connection: close`. About 150 requests | `h-cl-*`, `h-host-*`, `h-te-*`, `headers-2m`, `x-field-*` | `hyper` and `h2` answer without a text or reset the stream |
| Keeps `X-Hop`, `Keep-Alive`, `Proxy-Authenticate` on a WebSocket's `101` | `ws*` | Removes them (section 1 of the plan says so; section 7 doesn't) |
| Sends `100 Continue` twice (its own and the pod's), also to HTTP/1.0 | `expect-*`, `pod-c100` | Answers `100` once |
| `Expect: something` gets `417` | `expect-unknown` | Not mentioned |
| Plain HTTP on port 443 gets `400` with a text | `plain-to-443` | A TLS failure |
| Speaks HTTP/2 without TLS on port 80 (prior knowledge) | `h2c-preface` | Not mentioned |
| `308` to the host without its port | `redir-port`, `redir-otherport` | "`308` to `https://<Host as sent>`": with the port it would send visitors to port 80 over TLS |
| Forwards `#` as `%23`, `{}|^\\` and quotes percent-encoded, `GET host:80` as `GET 80`, `ftp://` targets | `fragment`, `path-marks`, `authority-get`, `abs-ftp` | Encodes four characters; `hyper` drops a fragment |
| Answers `502` to a chunk extension over 4 KiB or with spaces | `chunk-ext-10k`, `chunk-ext-space` | Likely `200` |
| Passes on a pod's answer with 900 headers or a 2 MB header | `pod-many-*`, `pod-bighdr-*` | `hyper`'s client stops at 100 headers and about 400 KiB unless told otherwise: then `502` |
| Answers a pod's `101` that nobody asked for with an empty `200` | `pod-s101` | Likely `502` |
| Leaves a connection that sends nothing open for more than 100 s | `t-nothing-sent` | "60 s for a client to send its headers" |
| Gives no answer to a first line shorter than the HTTP/2 preface (`hello`, `GET /` of HTTP/0.9) and keeps the connection | `garbage`, `http09` | Likely `400` at once |
| A stopped app with a fixed `scale` gets `503 no ready upstream` | `stopped` | The same. `v3.md` says `app is stopped` only for apps that requests wake |

`reference/answers-ref.json.gz` holds what 1.2.5 answered, and what its pods got, for the set as committed (run of
2026-12-24, from `h1/plain` the pod entries of the time limits removed). `check.py` compares each run's `ref` with it.

## Seen about 1.2.5 itself, in the run that shook the check out

Over HTTP/2, a path with raw spaces is written into the HTTP/1.1 request line a pod gets (22 of 6,840 heads in the
mutated run), and `CONNECT` reaches a pod with an empty `Host`. Sentence (3) fails on 1.2.5: 44 hostile cases reach a pod.

## Three groups (READINGS.md, VING-001 (1), (2))

The plan got a second table in section 7 after a trial of the finished ingress. It does not count for the verdict: the
verdict follows the first table as it stood at `39a68764f`. `check.py` sorts the requests into: allowed (first table or
a reading of this page), named only in the second table, named nowhere. The sorting (`second_table()`) cannot change a
verdict. Where the second table replaces a line of the first (a long target gets `431`, not `414`), the request is in
the second group.

## Repaired before the counted run

Both are settled by the first table and were errors of this check.

| Error | Repair |
|---|---|
| Caddy writes `Via` with the protocol's version; `1.0 Caddy` was not dropped (HTTP/1.0 requests, a pod's HTTP/1.0 answer) | All three versions are dropped from `ref` |
| `pod-gzip`: Caddy asked the pod for gzip itself and unpacked the answer, so `ref` has no `Content-Length`. 1.2.6 does not ask, and the pod's plain answer keeps its length | Where `ref`'s pod was asked for gzip that the client never sent, `Content-Length` and `Transfer-Encoding` of that answer are not compared. Status, other headers and body are |

After the counted run, `second_table()` was repaired: it copied one side's answer over the other, which `judge()` then
read differently. It sorts only; the verdict lines did not change.

After the smoke run, one allowance was added that the first table names ("bare line feeds"): `lf-after-post`.

## Smoke run

To see that the fixture comes up and every observation finds its field, without judging: in `aws.sh`, export `ONLY`
(substrings of `kind/id`, comma-separated) and `COUNT` (mutated requests). Its verdict lines count for nothing.
