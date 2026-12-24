# VING-001: FAIL (24 December 2026)

Sentences (1), (2) and (3) failed. Sentence (4) passed, and the negative control was observed. Attempt 1 of 2.

- Product: `release/1.2.6` at `71880554a` (checked at `check/VING-001` `d59d960b`, no difference in `daemon/src`,
  `daemon/Cargo.*` or `sdk/python/src`). Reference: 1.2.5 `5deee38c`.
- Machine: one AWS `m7i.xlarge`, 19 minutes. Three one-machine clusters: 1.2.5, the product, the control.
- Compared: 1,130 requests (1,108 of the set, 6 time limits, 16 TLS handshakes).

| Sentence | Result | Number |
|---|---|---|
| (1) status, headers, body equal or listed in section 7 | FAIL | 100 requests differ beyond the first table (104 differences) |
| (2) what the pod got equal but for the same list | FAIL | 80 requests (80 differences) |
| (3) no hostile request reaches the pod | FAIL | 1 reached a pod (1.2.5: 44). Mutated run: 0 of 9,125 pod heads malformed |
| (4) 100,000 mutated requests stop nothing | PASS | seed 1001, 160 s, 0 of 100 control rounds not all `200`, same processes, 0 panics |
| Control: paths matched without the segment rule fail (1) | observed | 17 path requests answer unlike 1.2.5 (`/apix` reaches `api`). The product: none |

## Three groups

Only the first table of section 7, as at `39a68764f`, counts for the verdict ([READINGS](../../../READINGS.md)).

| Group, in requests | (1) | (2) |
|---|---|---|
| Differ and are allowed: first table, or a reading in [EXPECTED](../../helpers/VING-001/EXPECTED.md) | 902 | 717 |
| Named only in the second table | 97 | 70 |
| Named nowhere | 3 | 10 |

## Named nowhere

| Request | Sentence | 1.2.5 | 1.2.6 |
|---|---|---|---|
| `x-trailers-pseudo` (h2): `:path: /evil` in the trailers | (1) (2) (3) | Stream reset, no pod got it | `200`. The pod got it, see below |
| `cl-short-body`: body shorter than `Content-Length`, then the client closes its side | (1) | `200` in clear, `502` over TLS (it varies between runs) | `400` |
| `x-cl-long` (h2): `content-length: 10`, 3 bytes | (2) | The pod got an unfinished request | The pod gets nothing |
| `half-close-after`, `half-close-slow-pod`: the client closes its sending side after a `GET` | (2) | Empty `200`, no pod got it | No answer, and the pod got the request. (The missing answer is in the second table) |
| `http10-upgrade`, `ws-post`: an upgrade that is ignored | (2) | The pod gets `Sec-WebSocket-Key`, `Sec-WebSocket-Version` | `Sec-Websocket-Key`, `Sec-Websocket-Version` |

**The one hostile request that reached a pod.** The pod got `POST / HTTP/1.1` with `Host: tls.test`,
`Transfer-Encoding: chunked`, `X-Forwarded-For`, `X-Forwarded-Host`, `X-Forwarded-Proto: https`, the body `abc`, complete,
and no trailer. The pseudo header is dropped, the request is served instead of refused.

## Named only in the second table

A name without a transport was sent in clear and over TLS, with the same result.

| Row of the second table | (1) | (2) |
|---|---|---|
| 100 Continue once | `expect-big`, `expect-body-at-once`, `expect-chunked`, `expect-http10`, `expect-no-body`, `expect-wait`, `expect-wait-upper`, `pod-c100` (clear, TLS, h2), `expect` (h2) |  |
| HTTP/2 without TLS: other settings | `h2c-preface` (clear) |  |
| Upgrade ignored in HTTP/1.0 and with a body | `http10-upgrade` |  |
| Upgrade: h2c not passed on | `h2c-pod-accepts` | `h2c-in-list`, `h2c-pod-accepts`, `h2c-unnamed-settings`, `h2c-upgrade`, `h2c-upper` |
| a GET is not sent again |  | `fail-bad-GET`, `fail-get-body-close`, `fail-half-GET`, `pod-ctl`, `pod-twolen` (clear, TLS, h2), `pod-bad` (h2) |
| a silent connection is closed after 60 s | `t-nothing-sent` (clear) |  |
| bad or huge chunk line and trailers: 400 | `chunk-ext-200k`, `trailer-bad`, `trailer-huge` | `trailer-bad` |
| broken HTTP/2 request: reset without a text | `x-authority-empty` (h2), `x-authority-space` (h2), `x-cl-long` (h2), `x-field-connection-43` (h2), `x-field-keep-alive-44` (h2), `x-field-proxy-connection-45` (h2), `x-field-te-48` (h2), `x-field-transfer-encoding-46` (h2), `x-field-upgrade-47` (h2), `x-method-space` (h2) |  |
| chunk extensions accepted | `chunk-ext-10k`, `chunk-ext-space` | `chunk-ext-10k`, `chunk-ext-space` |
| closed sending side: no answer | `half-close-after`, `half-close-slow-pod` |  |
| head over 64 KiB: 431 | `head-lines-140k`, `head-lines-270k`, `head-lines-70k`, `head-size-127k`, `head-size-129k` (clear, TLS, h2), `head-size-255k`, `head-size-257k` (clear, TLS, h2), `head-size-512k`, `head-size-65k` (clear, TLS, h2), `header-value-100k`, `header-value-500k`, `headers-900k` (clear, TLS, h2), `query-70k`, `target-70k` (clear, TLS, h2) | `head-lines-140k`, `head-lines-270k`, `head-lines-70k`, `head-size-127k`, `head-size-129k` (clear, TLS, h2), `head-size-255k`, `head-size-257k` (clear, TLS, h2), `head-size-512k`, `head-size-65k` (clear, TLS, h2), `header-value-100k`, `header-value-500k`, `headers-900k` (clear, TLS, h2) |
| over TLS an HTTP/0.9 line gets no answer + unreadable first line: 400 at once | `http09` (TLS) |  |
| pod breaks off its answer: what came is passed on | `fail-short-GET`, `pod-short` (h2) |  |
| pod's answer head over 256 KiB: 502 | `pod-bighdr-2000000`, `pod-bighdr-500000`, `pod-bighdr-300000` (TLS) |  |
| unasked 101: 502 | `pod-s101` |  |
| underscore forwarding headers dropped |  | `under-after-own`, `under-for`, `under-mixed`, `under-three` (clear, TLS, h2), `underscores` |
| unreadable first line: 400 at once | `garbage` (clear) |  |
| user@host and host:port targets: 400 | `abs-userinfo` (clear), `authority-get`, `x-authority-userinfo` (h2) | `abs-userinfo` (clear), `authority-get` |

## What a reader has to know about the check

- Six hostile requests that 1.2.5 forwards are refused by 1.2.6 and are counted as allowed, because the row says they
  never reach a pod: `te-http10` (clear, TLS), H2 `x-cl-two`, `x-host-two`, `x-path-space`, `x-trailers-forbidden`.
  [EXPECTED](../../helpers/VING-001/EXPECTED.md) wrote this down before any run; READINGS does not have it. Counting
  them would change no result.
- Repaired before the run, both settled by the first table: `Via: 1.0 Caddy` was not dropped, and `pod-gzip` differed
  because Caddy asked the pod for gzip itself. `lf-after-post` may get `400` ("bare line feeds"), added after the smoke
  run.
- After the run only the sorting into groups was repaired (it compared emptied answers wrongly and listed 67 and 47
  requests as named nowhere). The saved answers judged again give the same verdict lines; the numbers above are from
  that.
- 1.2.5 answered 6 of 1,103 requests unlike its stored answers of an earlier run, by timing (`chunk-unfinished`,
  `body-early-refuse`, `cl-short-body`, `expect-refused`, `resp-chunked-0`).

## Raw files and how to run it again

[verdict.log](assets/VING-001/verdict.log) (the run's verdict lines), [groups.json.gz](assets/VING-001/groups.json.gz),
[answers-ref.json.gz](assets/VING-001/answers-ref.json.gz), [answers-product.json.gz](assets/VING-001/answers-product.json.gz)
(every answer and what each pod got), [fuzz.json](assets/VING-001/fuzz.json).

```
scripts/aws/check run VING-001 --ref check/VING-001
python3 docs/testing/1.2.6/daemon/helpers/VING-001/check.py --judge <folder with the answers files>
```
