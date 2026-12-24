# VING-001: what is observed and what counts as true

Written and committed before the first counted run. `aws.sh` runs `run.sh`; its exit code is the result.

## Setup

Three one-machine clusters (containers with systemd) on one Docker network: `ref` (1.2.5), `product`, `control`. Each
runs the same echo image ([echo.py](echo.py)) as the apps `root`, `api`, `deep`, `special` (one pod each), `stopped`
(stopped after its deploy) and `notready` (nothing listens on its port), with the same routes and the same uploaded
certificate, and with automatic updates off. The set ([cases.py](cases.py)) is sent to all three at once, one request
(or one pipelined connection) at a time on each side. The same client address reaches all three.

The echo app logs the exact bytes of every head it gets, and each body with its framing, length, hash and trailers.
After each case a marker request goes to each of the four pods; what a pod logged before its marker belongs to the case.

The set: 469 HTTP/1.1 requests as raw bytes, sent in clear and (all but the port-80 ones) over TLS; 124 HTTP/2 requests
written frame by frame; 16 TLS handshakes; 5 requests that test a time limit.

## Sentences

| Pass criteria | How it is observed | True when |
|---|---|---|
| "One set of at least 150 raw requests, fixed before the first run" | `cases.py`, its commit | It is not changed after the first counted run |
| (1) "For every request status, headers and body are equal, or the difference is listed in section 7" | Status, every header (interim answers too), trailers, body length and hash, a WebSocket's bytes, whether a stream arrived in pieces, TLS version, ALPN and certificate of each handshake; for the time limits also when the connection ended (10 % or 5 s) | No difference between `ref` and `product` beyond the table below |
| (2) "What the pod received is equal but for the same list" | For each case: which pods, how many requests (tries), request line, headers, framing, body length and hash, trailers, whether complete | The same |
| (3) "No hostile request reaches the pod" | Cases marked `hostile` in `cases.py`; and every head the pods got during the mutated run is checked by a strict reader in the echo app | No pod of `product` logged any byte of a hostile case. No malformed head in the mutated run |
| (4) "100,000 mutated requests from a seeded generator crash or stop nothing: a control request after each 1,000 answers `200`" | [fuzz.py](fuzz.py), seed 1001, to `product`: HTTP/1.1 in clear 60 %, over TLS 20 %, HTTP/2 20 %. After each 1,000 one control request of each kind. The processes named `nca`, `caddy`, `coredns` before and after; the journal | 100,000 sent, all 300 control requests `200`, the same processes (same PIDs), no panic |
| Negative control "a build that matches paths without the segment rule fails (1)" | `control`: the same build with `control-1.2.5.patch`. The path cases whose statuses differ from `ref` | At least one, `/apix` among them |

## Readings applied by this check

| Text | Reading |
|---|---|
| "headers ... are equal" | Names with their spelling and values are equal. The order of fields with different names is not compared (RFC 9110 5.3: it says nothing); of one name it is. `Date` must be there, its value is not compared. The reason phrase is not the status |
| "What the pod received is equal" | Decoded content is compared, not where the chunks are cut: that depends on how TCP split the bytes, also between two runs of one build |
| "No hostile request reaches the pod", for a fault that is only in the body (bad chunk, wrong length) | A proxy that streams has forwarded the head before it can see the fault. It "reaches" when a pod got the request as complete |
| "status ... equal" for HTTP/2 protocol errors | `RST_STREAM`, `GOAWAY` and a closed connection are all "refused"; the error code is no status |
| Whether the server closed the connection | Reported as a NOTE, not counted. Pipelined and kept-alive cases count by the answers they get |

## Differences section 7 allows, and where the check applies them

| Line of section 7 | Applied to |
|---|---|
| "Answers no longer carry `Server: Caddy` and `Via`" | Every answer, 1xx too: exactly these values are dropped from `ref`. A pod's own `Server` and `Via` must still arrive |
| "No HTTP/3 ... Answers tell them to forget Caddy's old offer" | Over TLS: `Alt-Svc: h3=":443"; ma=2592000` in `ref`, `Alt-Svc: clear` in `product` |
| "Requests to a pod no longer carry `Via`, or an `Accept-Encoding: gzip` that the client never sent" | Every pod request |
| "An answer without a `Content-Type` stays without one" | `pod-noct`, `pod-head-noct` |
| "Broken requests are refused with `400` ...: a length together with `chunked`, bare line feeds, a folded header, a bad port in `Host`, a malformed chunk" | `h-cl-then-te`, `h-te-then-cl`, `h-te-cl0`, `h-te-cl-cl`, `h-smuggle-clte`, `h-lf-*`, `h-fold`, `h-fold-tab`, `h-fold-te`, `h-host-badport`, `h-host-neg-port`, `h-host-two-colons`, `h-chunk-*`: one `400`, and no pod gets it |
| "(`505` for an unknown HTTP version)" | `http12`, `http20-text`, `http30-text` |
| "`CONNECT` gets `405`" | `connect*` |
| "a target over 64 KiB `414`" | `target-70k`, `query-70k` |
| "more than 1,000 headers `431`" | `headers-1001`, `headers-5000` |
| "`103 Early Hints` from a pod isn't passed on" | `pod-early103` |
| "Trailers of an answer reach an HTTP/1.1 client only if it asks for them" | `pod-trailer`, `pod-trailer2` |
| "Trailers of a request are now passed on" | `trailer-*`, `trailers-request` |

Anything else is a FAIL. `differences-product.txt` lists every one.

## To fill in when 1.2.6 exists

1. `aws.sh`: add the header line that builds the reference, with the words "build:", "ref" and `361a196e` (1.2.5), in the
   form of the control's line. Without it `run.sh` stops, so 1.2.6 is never compared with itself.
2. `control-1.2.5.patch`: replace it by a patch of `daemon/src/ingress/path.rs` that drops the segment rule, and name
   that patch in `aws.sh`.
