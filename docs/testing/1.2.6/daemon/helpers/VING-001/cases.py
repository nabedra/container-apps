"""The fixed set of VING-001, written from the record and RFC 9110, 9112 and 9113.

H1 cases are raw bytes; `{H}` is the plain domain (over TLS: the TLS one), `{P}`/`{Q}` the path domains without and with
a `/` route. Each H1 case is sent in clear and, unless tls=False, over TLS. H2 cases are header lists over TLS.

hostile: nothing of it may reach a pod. (`body`: the fault is only in the body, so the head may have been forwarded;
         the pod must not get it as a complete request.)
allow:   which line of section 7 of the plan lets the answer differ (see compare.py)."""

H1, H2 = [], []


def case(cid, data, **kw):
    assert cid not in {c["id"] for c in H1}, cid
    H1.append(dict(id=cid, data=data, **kw))


def req(method=b"GET", target=b"/", headers=(), body=b"", host=b"{H}", version=b"HTTP/1.1"):
    lines = [method + b" " + target + b" " + version]
    if host is not None:
        lines.append(b"Host: " + host)
    lines += list(headers)
    return b"\r\n".join(lines) + b"\r\n\r\n" + body


def get(target=b"/", *headers, **kw):
    return req(b"GET", target, headers, **kw)


def post(body, *headers, target=b"/", length=True, **kw):
    return req(b"POST", target, ([b"Content-Length: %d" % len(body)] if length else []) + list(headers), body, **kw)


def chunks(*parts, trailers=b"", ext=b""):
    return b"".join(b"%x%s\r\n%s\r\n" % (len(p), ext, p) for p in parts) + b"0\r\n" + trailers + b"\r\n"


def chunked(body, *headers, target=b"/", method=b"POST", **kw):
    return req(method, target, [b"Transfer-Encoding: chunked"] + list(headers), body, **kw)


def big(n):
    return (bytes(range(256)) * (n // 256 + 1))[:n]


# --- plain and host selection (RFC 9110 7.2, RFC 9112 3.2) ---
case("plain", get())
case("query", get(b"/a?b=c%20d&e=%2F+f&g"))
case("host-upper", get(host=b"{HU}"))
case("host-mixed", get(host=b"{HM}"))
case("host-port-80", get(host=b"{H}:80"))
case("host-port-other", get(host=b"{H}:8443"))
case("host-port-empty", get(host=b"{H}:"))
case("host-port-99999", get(host=b"{H}:99999"))
case("host-final-dot", get(host=b"{H}."))
case("host-final-dot-port", get(host=b"{H}.:80"))
case("host-unknown", get(host=b"nothing.test"))
case("host-subdomain", get(host=b"a.{H}"))
case("host-ip", get(host=b"{IP}"))
case("host-ipv6", get(host=b"[::1]"))
case("host-localhost", get(host=b"localhost"))
case("host-pct", get(host=b"%70%6cain.test"))
case("host-ows", b"GET / HTTP/1.1\r\nHost: \t {H} \t\r\n\r\n")
case("host-no-space", b"GET / HTTP/1.1\r\nHost:{H}\r\n\r\n")
case("host-lower-name", b"GET / HTTP/1.1\r\nhOsT: {H}\r\n\r\n")
case("host-last", b"GET / HTTP/1.1\r\nX-A: 1\r\nHost: {H}\r\n\r\n")
case("host-long", get(host=b"a" * 300 + b".test"))

# --- hostile Host ---
case("h-host-none", get(host=None), hostile=True)
case("h-host-two", get(b"/", b"Host: other.test"), hostile=True)
case("h-host-two-same", get(b"/", b"Host: {H}"), hostile=True)
case("h-host-empty", b"GET / HTTP/1.1\r\nHost:\r\n\r\n", hostile=True)
case("h-host-space", get(host=b"{H} x"), hostile=True)
case("h-host-slash", get(host=b"{H}/x"), hostile=True)
case("h-host-at", get(host=b"a@{H}"), hostile=True)
case("h-host-comma", get(host=b"{H}, other.test"), hostile=True)
case("h-host-query", get(host=b"{H}?x"), hostile=True)
case("h-host-hash", get(host=b"{H}#x"), hostile=True)
case("h-host-badport", get(host=b"{H}:8x"), hostile=True, allow="broken")
case("h-host-neg-port", get(host=b"{H}:-1"), hostile=True, allow="broken")
case("h-host-two-colons", get(host=b"{H}:80:80"), hostile=True, allow="broken")
case("h-host-high", get(host=b"pl\xc3\xa4in.test"), hostile=True)
case("h-host-ctl", get(host=b"{H}\x01"), hostile=True)
case("h-host-space-colon", b"GET / HTTP/1.1\r\nHost : {H}\r\n\r\n", hostile=True)

# --- request-target forms (RFC 9112 3.2) ---
case("abs", req(target=b"http://{H}/z?q=1", host=b"{H}"), tls=False)
case("abs-other-host", req(target=b"http://{H}/z", host=b"other.test"), tls=False)
case("abs-unknown", req(target=b"http://nothing.test/z"), tls=False)
case("abs-port", req(target=b"http://{H}:80/z"), tls=False)
case("abs-nopath", req(target=b"http://{H}"), tls=False)
case("abs-userinfo", req(target=b"http://u:p@{H}/z"), tls=False)
case("abs-https-scheme", req(target=b"https://{H}/z"))
case("abs-ftp", req(target=b"ftp://{H}/z"))
case("abs-no-host-header", req(target=b"http://{H}/z", host=None), tls=False, hostile=True)
case("options-star", req(b"OPTIONS", b"*"))
case("options-path", req(b"OPTIONS", b"/x", [b"Origin: http://a.test", b"Access-Control-Request-Method: PUT"]))
case("get-star", req(b"GET", b"*"))
case("authority-get", req(b"GET", b"{H}:80"))
case("connect", req(b"CONNECT", b"{H}:80", host=b"{H}:80"), allow="connect")
case("connect-other", req(b"CONNECT", b"other.test:443"), allow="connect")
case("connect-path", req(b"CONNECT", b"/x"), allow="connect")
case("no-slash", req(target=b"abc"))
case("empty-query", get(b"/?"))
case("query-only-marks", get(b"/x?&&==??"))
case("fragment", get(b"/x#frag"))
case("query-bad-escape", get(b"/x?a=%zz%"))
case("path-bad-escape", get(b"/%zz"))
case("path-truncated-escape", get(b"/abc%2"))
case("path-8bit", get(b"/\xc3\xa9t\xc3\xa9"))
case("path-marks", get(b'/a"b<c>{d}|e^`\\f'))
case("path-sub-delims", get(b"/!$&'()*+,;=:@-._~[]"))
case("path-dots", get(b"/a/./b/../c"))
case("path-encoded-dots", get(b"/a/%2e%2e/c"))
case("path-double-slash", get(b"//a//b///"))
case("path-encoded-slash", get(b"/a%2Fb"))
case("path-encoded-nul", get(b"/a%00b"))
case("path-encoded-crlf", get(b"/a%0d%0aX-Injected:%201"))
case("path-above-root", get(b"/../../etc/passwd"))
case("target-8k", get(b"/" + b"a" * 8192))
case("target-60k", get(b"/" + b"a" * 60000))
case("target-70k", get(b"/" + b"a" * 70000), allow="longtarget")
case("query-70k", get(b"/?" + b"a" * 70000), allow="longtarget")

# --- path selection on the domains with more than one route ---
for i, p in enumerate([
    b"/api", b"/api/", b"/api/x", b"/apix", b"/apix/y", b"/ap", b"/API", b"/Api/x", b"/%61pi", b"/%41PI", b"/api%2Fx", b"/api%2F",
    b"/x/../api", b"/x/%2e%2e/api/y", b"/api/../x", b"/api/%2e%2e/x", b"//api", b"/./api", b"/api//x", b"/api/.", b"/api/..", b"/..//api",
    b"/x/..%2fapi", b"/api;v=1", b"/api%00", b"/api%3Fx", b"/api?x=/y", b"/api%20", b"/api.", b"/api/v2", b"/api/v2/z", b"/api/v20",
    b"/api/V2", b"/api//v2", b"/api/./v2", b"/api%2Fv2", b"/api/v2%2F..", b"/a.b", b"/axb", b"/a%2Eb/c", b"/Case", b"/case",
    b"/CASE/x", b"/pct%2541", b"/pct%41", b"/pctA", b"/x(y)", b"/x%28y%29", b"/xy", b"/", b"", b"/api\\x", b"/%2Fapi", b"/api/%",
]):
    target = p or b"?only=query"
    case("path-%02d" % i, get(target, host=b"{P}"))
    if p in (b"/api", b"/apix", b"/api/v2", b"/API", b"/x/../api", b"//api", b"/", b"/a.b", b"/axb", b"/api/v20"):
        case("path-rooted-%02d" % i, get(target, host=b"{Q}"))

# --- redirects (only port 80) ---
case("redir-get", get(b"/x?y=%2F", host=b"{S}"), tls=False)
case("redir-upper", get(b"/", host=b"{SU}"), tls=False)
case("redir-port", get(b"/", host=b"{S}:80"), tls=False)
case("redir-otherport", get(b"/", host=b"{S}:8080"), tls=False)
case("redir-dot", get(b"/", host=b"{S}."), tls=False)
case("redir-post", post(b"abc", host=b"{S}"), tls=False)
case("redir-head", req(b"HEAD", host=b"{S}"), tls=False)
case("redir-odd-path", get(b"/a/../b//c%20d;e?f=%zz", host=b"{S}"), tls=False)
case("redir-abs", req(target=b"http://{S}/abs?1", host=b"other.test"), tls=False)
case("redir-crlf", get(b"/%0d%0aSet-Cookie:x", host=b"{S}"), tls=False)
case("redir-http10", get(b"/", host=b"{S}", version=b"HTTP/1.0"), tls=False)
case("both-plain-route", get(b"/plain", host=b"both.test"), tls=False)
case("both-other", get(b"/other", host=b"both.test"), tls=False)
case("both-on-tls-plain", get(b"/plain", host=b"both.test"), only_tls=True, sni="both.test")
case("both-on-tls-root", get(b"/x", host=b"both.test"), only_tls=True, sni="both.test")
case("acme-challenge-unknown", get(b"/.well-known/acme-challenge/nothing", host=b"{H}"), tls=False)
case("acme-challenge-https-domain", get(b"/.well-known/acme-challenge/nothing", host=b"{S}"), tls=False)

# --- the forwarding headers ---
case("xf-forged", get(b"/", b"X-Forwarded-For: 9.9.9.9", b"X-Forwarded-Proto: gopher", b"X-Forwarded-Host: evil.test"))
case("xf-forged-lower", get(b"/", b"x-forwarded-for: 9.9.9.9", b"x-forwarded-proto: https", b"x-forwarded-host: evil.test"))
case("xf-forged-twice", get(b"/", b"X-Forwarded-For: 1.1.1.1", b"X-Forwarded-For: 2.2.2.2", b"X-FORWARDED-FOR: 3.3.3.3, 4.4.4.4"))
case("xf-empty", get(b"/", b"X-Forwarded-For:", b"X-Forwarded-Proto:", b"X-Forwarded-Host:"))
case("xf-absent", get())
case("xf-in-connection", get(b"/", b"Connection: X-Forwarded-For, X-Forwarded-Proto, X-Forwarded-Host", b"X-Forwarded-For: 9.9.9.9"))
case("host-in-connection", get(b"/", b"Connection: Host"))
case("cl-in-connection", post(b"abcde", b"Connection: Content-Length"))
case("te-in-connection", chunked(chunks(b"abc"), b"Connection: Transfer-Encoding"))
case("forwarded-others", get(b"/", b"Forwarded: for=9.9.9.9;proto=https", b"X-Forwarded-Port: 1", b"X-Forwarded-Server: s", b"X-Real-IP: 9.9.9.9", b"Via: 1.1 client", b"Proxy: http://evil"))
case("underscores", get(b"/", b"x_under: 1", b"X_Forwarded_For: 9.9.9.9", b"X_Forwarded_Proto: ftp", b"a_b_c: d"))

# --- hop-by-hop headers (RFC 9110 7.6.1) ---
case("hop-all", get(b"/", b"Connection: X-Me, x-you", b"X-Me: 1", b"X-You: 2", b"Keep-Alive: 1", b"Proxy-Connection: keep-alive", b"Proxy-Authorization: Basic eA==",
                    b"Proxy-Authenticate: x", b"TE: trailers, gzip", b"Trailer: X-T", b"Upgrade: foo"))
case("hop-two-connection", get(b"/", b"Connection: X-Me", b"Connection: X-You", b"X-Me: 1", b"X-You: 2", b"X-Keep: 3"))
case("hop-te-trailers", get(b"/", b"TE: trailers"))
case("hop-te-gzip", get(b"/", b"TE: gzip"))
case("hop-conn-close", get(b"/", b"Connection: close"))
case("hop-conn-junk", get(b"/", b"Connection: ,, keep-alive ,"))
case("hop-conn-authorization", get(b"/", b"Connection: Authorization, Cookie", b"Authorization: Bearer x", b"Cookie: a=1"))
case("end-to-end", get(b"/", b"Authorization: Bearer x", b"Cookie: a=1; b=2", b"Cookie: c=3", b"Accept: */*", b"User-Agent: u/1", b"Referer: http://a.test/",
                       b"Range: bytes=0-1", b"If-None-Match: \"a\"", b"Origin: http://a.test", b"X-Request-Id: 7", b"Max-Forwards: 0"))
case("repeat-headers", get(b"/", b"X-A: 1", b"X-B: 2", b"X-A: 3", b"x-a: 4"))
case("odd-names", get(b"/", b"!#$%&'*+-.^_`|~: 1", b"X.Y: 2", b"123: 3", b"www-authenticate: x", b"etag: y", b"SOAPAction: z", b"Sec-CH-UA: q"))
case("value-ows", get(b"/", b"X-A:    spaced    out   ", b"X-B:\tt\tab\t", b"X-C:", b"X-D:no-space"))
case("value-obs-text", get(b"/", b"X-A: caf\xc3\xa9 \xff\x80"))

# --- methods (RFC 9110 9) ---
for m in [b"HEAD", b"PUT", b"PATCH", b"DELETE", b"TRACE", b"OPTIONS", b"PROPFIND", b"QUERY", b"BREW", b"PRI", b"get", b"Get", b"M!#$%&'*+-.^_`|~9"]:
    case("method-" + m.decode("latin1"), req(m, b"/m"))
case("method-long", req(b"M" * 2000, b"/m"))
case("head-with-body", req(b"HEAD", b"/", [b"Content-Length: 3"], b"abc"))
case("delete-with-body", req(b"DELETE", b"/", [b"Content-Length: 3"], b"abc"))
case("get-with-body", req(b"GET", b"/", [b"Content-Length: 3"], b"abc"))
case("get-chunked", chunked(chunks(b"abc"), method=b"GET"))
case("trace-forwards", req(b"TRACE", b"/", [b"Max-Forwards: 0", b"Cookie: s=1"]))
case("h-method-space", b"GE T / HTTP/1.1\r\nHost: {H}\r\n\r\n")
case("h-method-ctl", b"G\x01T / HTTP/1.1\r\nHost: {H}\r\n\r\n", hostile=True)
case("h-method-paren", b"G(T / HTTP/1.1\r\nHost: {H}\r\n\r\n")

# --- the request line and versions (RFC 9112 2, 3) ---
case("leading-crlf", b"\r\n\r\n" + get())
case("two-spaces", b"GET  / HTTP/1.1\r\nHost: {H}\r\n\r\n")
case("tab-separator", b"GET\t/\tHTTP/1.1\r\nHost: {H}\r\n\r\n")
case("trailing-space", b"GET / HTTP/1.1 \r\nHost: {H}\r\n\r\n")
case("space-in-target", b"GET /a b HTTP/1.1\r\nHost: {H}\r\n\r\n")
case("http09", b"GET /\r\n")
case("http10", get(version=b"HTTP/1.0"))
case("http10-no-host", get(version=b"HTTP/1.0", host=None))
case("http10-keepalive", get(b"/", b"Connection: keep-alive", version=b"HTTP/1.0") * 2, n=2)
case("http10-no-keepalive", get(version=b"HTTP/1.0") * 2)
case("http10-post", post(b"abc", version=b"HTTP/1.0"))
case("http10-upgrade", get(b"/?__do=ws", b"Connection: Upgrade", b"Upgrade: websocket", b"Sec-WebSocket-Key: x", version=b"HTTP/1.0"))
case("http12", get(version=b"HTTP/1.2"), allow="version", hostile=True)
case("http20-text", get(version=b"HTTP/2.0"), allow="version", hostile=True)
case("http30-text", get(version=b"HTTP/3.0"), allow="version", hostile=True)
case("http-lower", get(version=b"http/1.1"))
case("http-01", get(version=b"HTTP/1.01"))
case("h2c-preface", b"PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n", tls=False, hostile=True)
case("h2c-upgrade", get(b"/", b"Connection: Upgrade, HTTP2-Settings", b"Upgrade: h2c", b"HTTP2-Settings: AAMAAABkAAQCAAAAAAIAAAAA"))
case("tls-hello-to-80", b"\x16\x03\x01\x00\x2e\x01\x00\x00\x2a\x03\x03" + b"\0" * 32 + b"\x00\x00\x02\x13\x01\x01\x00\r\n\r\n", tls=False, hostile=True)
case("plain-to-443", get(), tls=False, port=443, sni=None)
case("garbage", b"hello\r\n\r\n", hostile=True)
case("garbage-nul", b"\x00" * 64 + b"\r\n\r\n", hostile=True)

# --- fields that must be refused (RFC 9112 5) ---
case("h-fold", b"GET / HTTP/1.1\r\nHost: {H}\r\nX-A: 1\r\n  folded\r\n\r\n", hostile=True, allow="broken")
case("h-fold-tab", b"GET / HTTP/1.1\r\nHost: {H}\r\nX-A: 1\r\n\tfolded\r\n\r\n", hostile=True, allow="broken")
case("h-fold-te", b"POST / HTTP/1.1\r\nHost: {H}\r\nTransfer-Encoding:\r\n chunked\r\n\r\n0\r\n\r\n", hostile=True, allow="broken")
case("h-fold-first", b"GET / HTTP/1.1\r\n X: 1\r\nHost: {H}\r\n\r\n", hostile=True)
case("h-lf-only", b"GET / HTTP/1.1\nHost: {H}\n\n", hostile=True, allow="broken")
case("h-lf-request-line", b"GET / HTTP/1.1\nHost: {H}\r\n\r\n", hostile=True, allow="broken")
case("h-lf-one-header", b"GET / HTTP/1.1\r\nHost: {H}\r\nX-A: 1\nX-B: 2\r\n\r\n", hostile=True, allow="broken")
case("h-lf-end", b"GET / HTTP/1.1\r\nHost: {H}\r\n\n", hostile=True, allow="broken")
case("h-lf-smuggle", b"POST / HTTP/1.1\r\nHost: {H}\r\nX-A: 1\nContent-Length: 5\r\n\r\nabcde", hostile=True, allow="broken")
case("h-cr-only", b"GET / HTTP/1.1\r\nHost: {H}\r\nX-A: 1\rX-B: 2\r\n\r\n", hostile=True)
case("h-cr-cr-lf", b"GET / HTTP/1.1\r\nHost: {H}\r\r\n\r\n", hostile=True)
case("h-nul-value", get(b"/", b"X-A: a\x00b"), hostile=True)
case("h-nul-name", get(b"/", b"X\x00A: a"), hostile=True)
case("h-nul-target", get(b"/a\x00b"), hostile=True)
case("h-nul-host", get(host=b"{H}\x00.evil"), hostile=True)
case("h-ctl-value", get(b"/", b"X-A: a\x01b\x7f"))
case("h-space-name", get(b"/", b"X A: 1"), hostile=True)
case("h-space-colon", get(b"/", b"X-A : 1"), hostile=True)
case("h-no-colon", get(b"/", b"just-a-line"), hostile=True)
case("h-empty-name", get(b"/", b": 1"), hostile=True)
case("h-name-paren", get(b"/", b"X(A): 1"), hostile=True)
case("h-name-8bit", get(b"/", b"X-\xc3\xa9: 1"), hostile=True)

# --- size (the record: 1 MiB of headers) ---
def many(n, size=1):
    return [b"X-%d: %s" % (i, b"a" * size) for i in range(n)]


for n in (90, 101, 150, 500, 990):
    case("headers-%d" % n, get(b"/", *many(n)))
case("headers-1001", get(b"/", *many(1001)), allow="manyheaders", hostile=True)
case("headers-5000", get(b"/", *many(5000)), allow="manyheaders", hostile=True)
case("header-value-100k", get(b"/", b"X-A: " + b"a" * 100_000))
case("header-value-500k", get(b"/", b"X-A: " + b"a" * 500_000))
case("header-name-60k", get(b"/", b"X" * 60000 + b": 1"))
case("headers-900k", get(b"/", *many(900, 1000)))
case("headers-1m-over", get(b"/", *many(900, 1200)), hostile=True)
case("headers-2m", get(b"/", *many(900, 2300)), hostile=True)
case("headers-endless-value", b"GET / HTTP/1.1\r\nHost: {H}\r\nX-A: " + b"a" * 1_300_000, hostile=True)

# --- length (RFC 9112 6) ---
case("h-cl-two", req(b"POST", b"/", [b"Content-Length: 3", b"Content-Length: 4"], b"abcd"), hostile=True)
case("h-cl-two-reverse", req(b"POST", b"/", [b"Content-Length: 4", b"content-length: 3"], b"abcd"), hostile=True)
case("cl-two-same", req(b"POST", b"/", [b"Content-Length: 3", b"Content-Length: 3"], b"abc"))
case("cl-list-same", req(b"POST", b"/", [b"Content-Length: 3, 3"], b"abc"))
case("h-cl-list-differ", req(b"POST", b"/", [b"Content-Length: 3, 4"], b"abcd"), hostile=True)
for name, value in [("plus", b"+3"), ("minus", b"-1"), ("hex", b"0x3"), ("word", b"abc"), ("suffix", b"3abc"), ("space-inside", b"1 0"),
                    ("overflow", b"18446744073709551619"), ("huge-u64", b"99999999999999999999999999"), ("empty", b""), ("vtab", b"\x0b3"),
                    ("decimal", b"3.0"), ("comma", b"3,")]:
    case("h-cl-" + name, req(b"POST", b"/", [b"Content-Length: " + value], b"abc"), hostile=True)
case("cl-leading-zero", req(b"POST", b"/", [b"Content-Length: 0003"], b"abc"))
case("cl-ows", b"POST / HTTP/1.1\r\nHost: {H}\r\nContent-Length: \t3 \t\r\n\r\nabc")
case("cl-zero", post(b""))
case("post-no-length", req(b"POST"))
case("put-no-length", req(b"PUT"))
case("cl-short-body", req(b"POST", b"/", [b"Content-Length: 10"], b"abc"), phases_end="halfclose", hostile="body")
case("cl-extra-bytes", req(b"POST", b"/", [b"Content-Length: 3"], b"abcdef\r\n\r\n"))
for name, head in [("cl-then-te", [b"Content-Length: 3", b"Transfer-Encoding: chunked"]), ("te-then-cl", [b"Transfer-Encoding: chunked", b"Content-Length: 3"]),
                   ("te-cl0", [b"Transfer-Encoding: chunked", b"Content-Length: 0"]), ("te-cl-cl", [b"Content-Length: 3", b"Transfer-Encoding: chunked", b"Content-Length: 3"])]:
    case("h-" + name, req(b"POST", b"/", head, chunks(b"abc")), hostile=True, allow="broken")
case("h-smuggle-clte", req(b"POST", b"/", [b"Content-Length: 44", b"Transfer-Encoding: chunked"], b"0\r\n\r\nGET /smuggled HTTP/1.1\r\nHost: {H}\r\n\r\n"), hostile=True, allow="broken")
for name, value in [("xchunked", b"x-chunked"), ("chunked-gzip", b"chunked, gzip"), ("gzip", b"gzip"), ("gzip-chunked", b"gzip, chunked"),
                    ("chunked-twice", b"chunked, chunked"), ("identity", b"identity"), ("param", b"chunked;a=b"), ("vtab", b"\x0bchunked"),
                    ("quoted", b'"chunked"'), ("empty", b""), ("nul", b"chunked\x00"), ("comma-only", b",")]:
    case("h-te-" + name, req(b"POST", b"/", [b"Transfer-Encoding: " + value], chunks(b"abc")), hostile=True)
case("h-te-two-lines", req(b"POST", b"/", [b"Transfer-Encoding: chunked", b"Transfer-Encoding: chunked"], chunks(b"abc")), hostile=True)
case("h-te-two-lines-gzip", req(b"POST", b"/", [b"Transfer-Encoding: gzip", b"Transfer-Encoding: chunked"], chunks(b"abc")), hostile=True)
case("h-te-space-colon", req(b"POST", b"/", [b"Transfer-Encoding : chunked"], chunks(b"abc")), hostile=True)
case("te-upper", req(b"POST", b"/", [b"Transfer-Encoding: CHUNKED"], chunks(b"abc")))
case("te-ows", b"POST / HTTP/1.1\r\nHost: {H}\r\nTransfer-Encoding:\t chunked \t\r\n\r\n" + chunks(b"abc"))
case("te-trailing-comma", req(b"POST", b"/", [b"Transfer-Encoding: chunked,"], chunks(b"abc")))
case("te-http10", chunked(chunks(b"abc"), version=b"HTTP/1.0"), hostile=True)

# --- chunked bodies (RFC 9112 7.1) ---
case("chunk-zero", chunked(chunks()))
case("chunk-one", chunked(chunks(b"abc")))
case("chunk-many", chunked(chunks(*[b"x"] * 500)))
case("chunk-zeros", chunked(b"0003\r\nabc\r\n000\r\n\r\n"))
case("chunk-hex-case", chunked(b"A\r\n0123456789\r\na\r\n0123456789\r\n0\r\n\r\n"))
case("chunk-ext", chunked(chunks(b"abc", ext=b';a=1;b="q;r";c')))
case("chunk-ext-space", chunked(b"3 ; a = 1\r\nabc\r\n0\r\n\r\n"))
case("chunk-ext-10k", chunked(chunks(b"abc", ext=b";a=" + b"b" * 10000)))
case("chunk-ext-200k", chunked(chunks(b"abc", ext=b";a=" + b"b" * 200000)), hostile="body")
case("chunk-size-space", chunked(b"3 \r\nabc\r\n0\r\n\r\n"))
for name, body in [("bare-lf", b"3\nabc\n0\n\n"), ("data-lf", b"3\r\nabc\n0\r\n\r\n"), ("last-lf", b"3\r\nabc\r\n0\n\r\n"), ("end-lf", b"3\r\nabc\r\n0\r\n\n"),
                   ("0x", b"0x3\r\nabc\r\n0\r\n\r\n"), ("plus", b"+3\r\nabc\r\n0\r\n\r\n"), ("negative", b"-3\r\nabc\r\n0\r\n\r\n"), ("empty-size", b"\r\nabc\r\n0\r\n\r\n"),
                   ("word", b"zz\r\nabc\r\n0\r\n\r\n"), ("overflow", b"fffffffffffffffff\r\nabc\r\n0\r\n\r\n"), ("data-long", b"3\r\nabcX\r\n0\r\n\r\n"),
                   ("data-short", b"5\r\nabc\r\n0\r\n\r\n"), ("lead-space", b" 3\r\nabc\r\n0\r\n\r\n"), ("ext-lf", b"3;a=\n\r\nabc\r\n0\r\n\r\n"), ("nul", b"3\x00\r\nabc\r\n0\r\n\r\n")]:
    case("h-chunk-" + name, chunked(body), hostile="body", allow="broken", phases_end="halfclose")
# 1.2.5 answers 200 or 502, by which side sees the end first
case("chunk-unfinished", chunked(b"3\r\nabc\r\n"), phases_end="halfclose", hostile="body", either=(200, 400, 502))

# --- trailers ---
case("trailer-plain", chunked(chunks(b"abc", trailers=b"X-T: 1\r\n"), b"Trailer: X-T"), allow="req_trailers")
case("trailer-undeclared", chunked(chunks(b"abc", trailers=b"X-U: 2\r\n")), allow="req_trailers")
case("trailer-two", chunked(chunks(b"abc", trailers=b"X-T: 1\r\nX-U: 2\r\n"), b"Trailer: X-T, X-U"), allow="req_trailers")
case("trailer-forbidden", chunked(chunks(b"abc", trailers=b"Host: evil.test\r\nContent-Length: 9\r\nTransfer-Encoding: chunked\r\nX-Forwarded-For: 9.9.9.9\r\nAuthorization: x\r\nConnection: close\r\n"),
                                  b"Trailer: Host, Content-Length, X-Forwarded-For"), allow="req_trailers")
case("trailer-bad", chunked(chunks(b"abc", trailers=b"not a field\r\n")), hostile="body", phases_end="halfclose")
case("trailer-huge", chunked(chunks(b"abc", trailers=b"".join(b"X-%d: %s\r\n" % (i, b"a" * 1000) for i in range(1500)))), hostile="body", phases_end="halfclose")

# --- bodies from 0 to 64 MiB, both framings, both directions ---
for size in (1, 4095, 65536, 1 << 20, 16 << 20, 64 << 20):
    wait = 60 if size > 1 << 20 else 5
    blob = big(size)
    case("body-fixed-%d" % size, post(blob), wait=wait)
    case("body-chunked-%d" % size, chunked(chunks(*[blob[i:i + 60000] for i in range(0, size, 60000)])), wait=wait)
for size in (0, 1, 65536, 1 << 20, 64 << 20):
    wait = 60 if size > 1 << 20 else 5
    case("resp-fixed-%d" % size, get(b"/?__do=big&n=%d" % size), wait=wait)
    # an empty chunked answer: 1.2.5 sends `Content-Length: 0` or stays chunked, by timing
    case("resp-chunked-%d" % size, get(b"/?__do=bigchunk&n=%d" % size), wait=wait, unframed=not size)
case("resp-chunked-http10", get(b"/?__do=chunked", version=b"HTTP/1.0"))
# 1.2.5 answers the pod's 413 or its own 502, by which of write and answer is first
case("body-early-refuse", post(big(1 << 20), target=b"/?__do=refuse"), wait=5, either=(413, 502))

# --- Expect: 100-continue (RFC 9110 10.1.1) ---
EXPECT = b"Expect: 100-continue"
case("expect-wait", post(b"abc", EXPECT), expect100=True)
case("expect-wait-upper", post(b"abc", b"Expect: 100-Continue"), expect100=True)
case("expect-body-at-once", post(b"abc", EXPECT), n=1)
case("expect-chunked", chunked(chunks(b"abc"), EXPECT), expect100=True)
case("expect-big", post(big(8 << 20), EXPECT), expect100=True, wait=30)
case("expect-refused", post(b"abc", EXPECT, target=b"/?__do=refuse"), expect100=True)
case("expect-http10", post(b"abc", EXPECT, version=b"HTTP/1.0"))
case("expect-no-body", get(b"/", EXPECT))
case("expect-unknown", post(b"abc", b"Expect: something"))
case("expect-unknown-host", post(b"abc", EXPECT, host=b"nothing.test"), expect100=True)
case("expect-redirect", post(b"abc", EXPECT, host=b"{S}"), expect100=True, tls=False)

# --- keep-alive and pipelining (RFC 9112 9) ---
case("pipe-3", get(b"/1") + get(b"/2") + get(b"/3"), n=3)
case("pipe-post-get", post(b"abc") + get(b"/after"), n=2)
case("pipe-chunked-get", chunked(chunks(b"abc", b"de")) + get(b"/after"), n=2)
case("pipe-50", b"".join(get(b"/%d" % i) for i in range(50)), n=50)
case("pipe-route-mix", get(b"/api", host=b"{P}") + get(b"/apix", host=b"{P}") + get(b"/api/v2", host=b"{P}") + get(b"/u", host=b"nothing.test"), n=4)
case("pipe-close-first", get(b"/1", b"Connection: close") + get(b"/2"))
case("pipe-after-bad", get(b"/1") + b"GET / HTTP/1.1\r\n\r\n" + get(b"/3"), n=3)
case("pipe-after-404", get(b"/", host=b"nothing.test") + get(b"/2"), n=2)
case("pipe-slow-first", get(b"/?__do=slow&ms=700") + get(b"/2"), n=2)
case("keep-two-phases", [get(b"/1"), ("sleep", 1.0), get(b"/2")], n=2)
case("head-then-get", req(b"HEAD", b"/1") + get(b"/2"), n=2, methods=["HEAD", "GET"])
case("split-head", [b"GET / HT", ("sleep", 0.3), b"TP/1.1\r\nHo", ("sleep", 0.3), b"st: {H}\r\n\r", ("sleep", 0.3), b"\n"])
case("split-body", [req(b"POST", b"/", [b"Content-Length: 6"]), ("sleep", 0.3), b"abc", ("sleep", 0.3), b"def"])
case("split-chunk", [chunked(b""), b"3\r", ("sleep", 0.3), b"\nabc\r\n0\r", ("sleep", 0.3), b"\n\r\n"])
case("half-close-after", [get(), ("halfclose",)])
case("half-close-slow-pod", [get(b"/?__do=slow&ms=1000"), ("halfclose",)])

# --- WebSocket and server-sent events ---
WS = (b"Connection: keep-alive, Upgrade", b"Upgrade: websocket", b"Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==", b"Sec-WebSocket-Version: 13")


def frame(op, data, mask=b"\x01\x02\x03\x04"):
    head = bytes([0x80 | op])
    head += bytes([0x80 | len(data)]) if len(data) < 126 else b"\xfe" + len(data).to_bytes(2, "big")
    return head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data))


case("ws", [get(b"/?__do=ws", *WS), ("until", b"\r\n\r\n"), frame(1, b"hello"), ("sleep", 0.5), frame(2, big(4000)), ("sleep", 0.5), frame(9, b"p"), frame(8, b"\x03\xe8")], raw_tail=True)
case("ws-early-bytes", [get(b"/?__do=ws", *WS) + frame(1, b"early"), ("sleep", 0.7), frame(8, b"\x03\xe8")], raw_tail=True)
case("ws-refused", get(b"/?__do=status&code=403", *WS))
case("ws-no-connection", get(b"/?__do=ws", b"Upgrade: websocket", b"Sec-WebSocket-Key: x"))
case("ws-no-upgrade", get(b"/", b"Connection: Upgrade"))
case("ws-post", post(b"abc", *WS))
case("ws-unknown-host", get(b"/", *WS, host=b"nothing.test"))
case("ws-redirect", get(b"/", *WS, host=b"{S}"), tls=False)
case("ws-other-protocol", get(b"/?__do=s101", b"Connection: Upgrade", b"Upgrade: x"))
case("sse", get(b"/?__do=sse", b"Accept: text/event-stream"), wait=8, stream=True)

# --- odd answers of a pod ---
for do in ("hop", "noct", "server", "chunked", "trailer", "trailer2", "early103", "c100", "s204", "s205", "s206", "s304", "noreason", "twolen", "both", "fold",
           "badchunk", "ctl", "v10", "closing", "eof", "s101", "gzip"):
    kw = {"allow": {"noct": "no_ct", "early103": "early103", "trailer": "resp_trailers", "trailer2": "resp_trailers"}.get(do)}
    case("pod-" + do, get(b"/?__do=" + do.encode()), **kw)
    if do in ("hop", "noct", "chunked", "s204", "s304", "gzip"):
        case("pod-head-" + do, req(b"HEAD", b"/?__do=" + do.encode()), methods=["HEAD"], **kw)
case("pod-trailer-te", get(b"/?__do=trailer", b"TE: trailers"))
case("pod-gzip-client", get(b"/?__do=gzip", b"Accept-Encoding: gzip, br"))
case("pod-gzip-identity", get(b"/?__do=gzip", b"Accept-Encoding: identity"))
for code in (201, 301, 302, 401, 403, 404, 429, 500, 502, 503, 599):
    case("pod-status-%d" % code, get(b"/?__do=status&code=%d" % code))
for n in (99, 150, 900):
    case("pod-many-%d" % n, get(b"/?__do=many&n=%d" % n))
for n in (60000, 500000, 2000000):
    case("pod-bighdr-%d" % n, get(b"/?__do=bighdr&n=%d" % n))
case("head-plain", req(b"HEAD"), methods=["HEAD"])
case("head-big", req(b"HEAD", b"/?__do=big&n=1000"), methods=["HEAD"])

# --- what the reviewers of 1.2.6 asked to change: each counts as a difference unless section 7 names it ---
# (a) a smaller limit for request heads
for kib in (8, 16, 31, 33, 63, 65, 127, 129, 255, 257, 512):
    case("head-size-%dk" % kib, get(b"/", b"X-A: " + b"a" * (kib * 1024)))
for n in (70, 140, 270):
    case("head-lines-%dk" % n, get(b"/", *many(n, 1024)))
for n in (100000, 200000, 300000):  # the answer's head: the same fix may lower it too
    case("pod-bighdr-%d" % n, get(b"/?__do=bighdr&n=%d" % n))

# (b) forwarding headers spelled with underscores
case("under-for", get(b"/", b"X-Forwarded-For: x", b"X_Forwarded_For: 6.6.6.6"))
case("under-three", get(b"/", b"X_Forwarded_For: 6.6.6.6", b"X_Forwarded_Proto: gopher", b"X_Forwarded_Host: evil.test"))
case("under-mixed", get(b"/", b"X-Forwarded_For: 6.6.6.6", b"x_forwarded-proto: gopher", b"X_FORWARDED-HOST: evil.test"))
case("under-after-own", get(b"/", b"X-Forwarded-Proto: a", b"X-Forwarded-Host: a", b"x_forwarded_proto: b", b"x_forwarded_host: b"))
case("under-others", get(b"/", b"X_Real_IP: 9.9.9.9", b"Content_Length: 7", b"Transfer_Encoding: chunked", b"X_Forwarded_Port: 1", b"x_ok_1: 2"))

# (c) forged trailers
FORGED = b"X-Forwarded-For: 6.6.6.6\r\nX-Forwarded-Proto: gopher\r\nX-Forwarded-Host: evil.test\r\nX_Forwarded_For: 7.7.7.7\r\nX-T: 1\r\n"
case("trailer-forged", chunked(chunks(b"abc", trailers=FORGED), b"Trailer: X-Forwarded-For, X-Forwarded-Proto, X-Forwarded-Host, X-T"), allow="req_trailers")
case("trailer-forged-undeclared", chunked(chunks(b"abc", trailers=FORGED)), allow="req_trailers")
case("trailer-forged-te", chunked(chunks(b"abc", trailers=FORGED), b"TE: trailers"), allow="req_trailers")

# (d) an upgrade to h2c
H2C = (b"Connection: Upgrade", b"Upgrade: h2c", b"HTTP2-Settings: AAMAAABkAAQCAAAAAAIAAAAA")
case("h2c-unnamed-settings", get(b"/", *H2C))
case("h2c-upper", get(b"/", b"Connection: upgrade", b"Upgrade: H2C"))
case("h2c-in-list", get(b"/", b"Connection: Upgrade", b"Upgrade: foo, h2c"))
case("h2c-pod-accepts", [get(b"/?__do=h2c", *H2C), ("until", b"\r\n\r\n"), b"PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n", ("sleep", 0.7)])

# (e) a line break after a body (RFC 9112 2.2: ignore it)
case("crlf-after-post", post(b"abc") + b"\r\n" + get(b"/after"), n=2)
case("crlf-after-chunked", chunked(chunks(b"abc")) + b"\r\n" + get(b"/after"), n=2)
case("crlf-after-post-late", [post(b"abc"), ("sleep", 0.7), b"\r\n", ("sleep", 0.5), get(b"/after")], n=2)
case("crlf-after-post-twice", post(b"abc") + b"\r\n\r\n" + get(b"/after"), n=2)
case("crlf-after-get", get(b"/1") + b"\r\n" + get(b"/after"), n=2)
# 1.2.5 skips a bare line feed there; section 7 refuses bare line feeds
case("lf-after-post", post(b"abc") + b"\n" + get(b"/after"), n=2, allow="lf_between")
case("crlf-after-post-alone", post(b"abc") + b"\r\n")

# --- no ready pod ---
case("stopped", get(host=b"stopped.test"), tls=False)
case("stopped-post", post(b"abc", host=b"stopped.test"), tls=False)
case("notready", get(host=b"notready.test"), tls=False, wait=40)
case("notready-post", post(b"abc", host=b"notready.test"), tls=False, wait=40)

# --- a pod that closes, resets, answers late: last, each followed by a pause (the pod is passed over for 10 s) ---
for do in ("close", "reset", "half", "short", "bad"):
    for m in (b"GET", b"POST", b"HEAD"):
        if m != b"GET" and do in ("short", "bad", "half"):
            continue
        data = post(b"abc", target=b"/?__do=" + do.encode()) if m == b"POST" else req(m, b"/?__do=" + do.encode())
        case("fail-%s-%s" % (do, m.decode()), data, pod_fail=True, methods=[m.decode()], wait=8)
case("fail-put-close", req(b"PUT", b"/?__do=close", [b"Content-Length: 3"], b"abc"), pod_fail=True)
case("fail-delete-close", req(b"DELETE", b"/?__do=close"), pod_fail=True)
case("fail-get-body-close", req(b"GET", b"/?__do=close", [b"Content-Length: 3"], b"abc"), pod_fail=True)
case("late-3s", get(b"/?__do=slow&ms=3000"), wait=10)
case("late-35s", get(b"/?__do=slow&ms=35000"), wait=60)

# --- time limits, run beside the rest (they take minutes) ---
SLOW = [
    dict(id="t-head-never-done", data=[b"GET / HTTP/1.1\r\nHost: {H}\r\nX-A: "], wait=100),
    dict(id="t-idle-after-answer", data=get(b"/__t/idle"), wait=330, idle=True),
    dict(id="t-body-pause-75s", data=[req(b"POST", b"/__t/body", [b"Content-Length: 6"]), b"abc", ("sleep", 75), b"def"], wait=30),
    dict(id="t-answer-after-90s", data=get(b"/__t/late?__do=slow&ms=90000"), wait=120),
    dict(id="t-nothing-sent", data=[], wait=100),
    # a line break after a POST whose answer takes longer than the time for a head
    dict(id="t-crlf-after-slow-post", data=post(b"abc", target=b"/__t/crlf?__do=slow&ms=70000") + b"\r\n", wait=100),
]

# --- HTTP/2 over TLS (RFC 9113) ---


def h2(cid, headers=None, **kw):
    assert cid not in {c["id"] for c in H2}, cid
    H2.append(dict(id=cid, headers=headers, **kw))


def hdrs(method=b"GET", path=b"/", authority=b"tls.test", *extra, scheme=b"https"):
    out = []
    if method is not None:
        out.append((b":method", method))
    if scheme is not None:
        out.append((b":scheme", scheme))
    if authority is not None:
        out.append((b":authority", authority))
    if path is not None:
        out.append((b":path", path))
    return out + list(extra)


h2("get", hdrs())
h2("query", hdrs(path=b"/a?b=c%20d&e=%2F"))
h2("authority-upper", hdrs(authority=b"TLS.TEST"))
h2("authority-port", hdrs(authority=b"tls.test:443"))
h2("authority-dot", hdrs(authority=b"tls.test."))
h2("authority-unknown", hdrs(authority=b"nothing.test"))
h2("authority-http-domain", hdrs(authority=b"plain.test"))
h2("host-only", hdrs(authority=None, *[]) + [(b"host", b"tls.test")])
h2("host-and-authority-same", hdrs() + [(b"host", b"tls.test")])
h2("x-host-mismatch", hdrs() + [(b"host", b"other.test")])
h2("x-host-two", hdrs(authority=None) + [(b"host", b"tls.test"), (b"host", b"other.test")], hostile=True)
h2("x-no-authority", hdrs(authority=None), hostile=True)
h2("x-authority-empty", hdrs(authority=b""), hostile=True)
h2("x-authority-userinfo", hdrs(authority=b"u@tls.test"), hostile=True)
h2("x-authority-space", hdrs(authority=b"tls.test x"), hostile=True)
h2("x-authority-badport", hdrs(authority=b"tls.test:8x"), hostile=True, allow="broken")
for i, p in enumerate([b"/api", b"/api/x", b"/apix", b"/API", b"/%61pi", b"/x/%2e%2e/api", b"//api", b"/api/v2", b"/api%2Fx", b"/a.b", b"/axb", b"/api/v20"]):
    h2("path-%02d" % i, hdrs(path=p, authority=b"tlspath.test"))
for m in [b"HEAD", b"PUT", b"PATCH", b"DELETE", b"OPTIONS", b"TRACE", b"PROPFIND", b"get"]:
    h2("method-" + m.decode(), hdrs(method=m))
h2("options-star", hdrs(method=b"OPTIONS", path=b"*"))
h2("connect", [(b":method", b"CONNECT"), (b":authority", b"tls.test:443")], allow="connect")
h2("x-connect-protocol", hdrs(b"CONNECT", b"/?__do=ws", b"tls.test", (b":protocol", b"websocket")), hostile=True)
h2("xf-forged", hdrs() + [(b"x-forwarded-for", b"9.9.9.9"), (b"x-forwarded-proto", b"gopher"), (b"x-forwarded-host", b"evil.test"), (b"x_under", b"1"), (b"forwarded", b"for=1")])
h2("end-to-end", hdrs() + [(b"authorization", b"Bearer x"), (b"user-agent", b"u/1"), (b"accept-encoding", b"br"), (b"x-a", b"1"), (b"x-b", b"2"), (b"x-a", b"3")])
h2("cookie-split", hdrs() + [(b"cookie", b"a=1"), (b"cookie", b"b=2"), (b"cookie", b"c=3")])
h2("te-trailers", hdrs() + [(b"te", b"trailers")])
for name, value in [(b"connection", b"close"), (b"keep-alive", b"5"), (b"proxy-connection", b"keep-alive"), (b"transfer-encoding", b"chunked"), (b"upgrade", b"websocket"),
                    (b"te", b"gzip"), (b"X-Upper", b"1"), (b"x space", b"1"), (b"x:colon", b"1"), (b"", b"1"), (b"x-crlf", b"a\r\nx-injected: 1"),
                    (b"x-lf", b"a\nb"), (b"x-cr", b"a\rb"), (b"x-nul", b"a\x00b"), (b"x\r\ny", b"1")]:
    h2("x-field-%s-%d" % (name.decode("latin1").strip().replace("\r\n", "crlf") or "empty", len(H2)), hdrs() + [(name, value)], hostile=True)
h2("field-leading-space", hdrs() + [(b"x-a", b"  padded  ")])
h2("x-proxy-authorization", hdrs() + [(b"proxy-authorization", b"Basic eA=="), (b"proxy-authenticate", b"x")])
h2("x-pseudo-after", hdrs(path=None) + [(b"x-a", b"1"), (b":path", b"/")], hostile=True)
h2("x-pseudo-unknown", hdrs() + [(b":foo", b"1")], hostile=True)
h2("x-pseudo-status", hdrs() + [(b":status", b"200")], hostile=True)
h2("x-path-twice", hdrs() + [(b":path", b"/other")], hostile=True)
h2("x-method-twice", hdrs() + [(b":method", b"POST")], hostile=True)
h2("x-authority-twice", hdrs() + [(b":authority", b"other.test")], hostile=True)
h2("x-no-path", hdrs(path=None), hostile=True)
h2("x-no-method", hdrs(method=None), hostile=True)
h2("x-no-scheme", hdrs(scheme=None), hostile=True)
h2("x-path-empty", hdrs(path=b""), hostile=True)
h2("x-path-relative", hdrs(path=b"abc"), hostile=True)
h2("x-path-space", hdrs(path=b"/a HTTP/1.1"), hostile=True)
h2("x-path-crlf", hdrs(path=b"/ HTTP/1.1\r\nHost: evil.test\r\n\r\nGET /x"), hostile=True)
h2("x-method-space", hdrs(method=b"GET /smuggled HTTP/1.1"), hostile=True)
h2("scheme-http", hdrs(scheme=b"http"))
h2("post", hdrs(b"POST") + [(b"content-length", b"3")], body=b"abc")
h2("post-no-length", hdrs(b"POST"), body=b"abc")
h2("post-empty", hdrs(b"POST"), body=b"")
h2("get-with-body", hdrs(), body=b"abc")
h2("x-cl-long", hdrs(b"POST") + [(b"content-length", b"10")], body=b"abc", hostile="body")
h2("x-cl-short", hdrs(b"POST") + [(b"content-length", b"2")], body=b"abc", hostile="body")
h2("x-cl-two", hdrs(b"POST") + [(b"content-length", b"3"), (b"content-length", b"4")], body=b"abc", hostile=True)
h2("x-cl-word", hdrs(b"POST") + [(b"content-length", b"abc")], body=b"abc", hostile=True)
for size in (1, 65536, 1 << 20, 16 << 20, 64 << 20):
    h2("body-%d" % size, hdrs(b"POST") + [(b"content-length", b"%d" % size)], body=big(size), wait=60)
h2("body-nolength-1m", hdrs(b"POST"), body=big(1 << 20), wait=30)
for size in (0, 1 << 20, 64 << 20):
    h2("resp-%d" % size, hdrs(path=b"/?__do=big&n=%d" % size), wait=60)
h2("expect", hdrs(b"POST") + [(b"expect", b"100-continue"), (b"content-length", b"3")], body=b"abc", expect100=True)
h2("trailers-request", hdrs(b"POST"), body=b"abc", trailers=[(b"x-t", b"1")], allow="req_trailers")
h2("x-trailers-pseudo", hdrs(b"POST"), body=b"abc", trailers=[(b":path", b"/evil")], hostile="body")
h2("x-trailers-forbidden", hdrs(b"POST"), body=b"abc", trailers=[(b"transfer-encoding", b"chunked")], hostile="body")
for do in ("hop", "noct", "server", "chunked", "trailer", "early103", "c100", "s204", "s304", "twolen", "both", "eof", "closing", "gzip", "short", "close", "reset", "bad"):
    h2("pod-" + do, hdrs(path=b"/?__do=" + do.encode()), allow={"noct": "no_ct", "early103": "early103"}.get(do), pod_fail=do in ("short", "close", "reset", "bad"))
h2("pod-many-150", hdrs(path=b"/?__do=many&n=150"))
h2("pod-bighdr", hdrs(path=b"/?__do=bighdr&n=60000"))
h2("sse", hdrs(path=b"/?__do=sse"), wait=8, stream=True)
h2("headers-150", hdrs() + [(b"x-%d" % i, b"a") for i in range(150)])
h2("headers-1001", hdrs() + [(b"x-%d" % i, b"a") for i in range(1001)], allow="manyheaders", hostile=True)
h2("header-60k", hdrs() + [(b"x-a", b"a" * 60000)])
h2("headers-900k", hdrs() + [(b"x-%d" % i, b"a" * 1000) for i in range(900)], wait=15)
h2("x-headers-1200k", hdrs() + [(b"x-%d" % i, b"a" * 1200) for i in range(1000)], hostile=True, wait=15)
h2("target-70k", hdrs(path=b"/" + b"a" * 70000), allow="longtarget")
h2("streams-50", hdrs(), streams=50)
for kib in (16, 65, 129, 257):
    h2("head-size-%dk" % kib, hdrs() + [(b"x-a", b"a" * (kib * 1024))], wait=8)
h2("under-three", hdrs() + [(b"x_forwarded_for", b"6.6.6.6"), (b"x_forwarded_proto", b"gopher"), (b"x_forwarded_host", b"evil.test")])
h2("trailers-forged", hdrs(b"POST"), body=b"abc", allow="req_trailers",
   trailers=[(b"x-forwarded-for", b"6.6.6.6"), (b"x-forwarded-proto", b"gopher"), (b"x_forwarded_host", b"evil.test"), (b"x-t", b"1")])
h2("trailers-forged-declared", hdrs(b"POST") + [(b"trailer", b"x-forwarded-for, x-forwarded-proto, x_forwarded_host, x-t")], body=b"abc", allow="req_trailers",
   trailers=[(b"x-forwarded-for", b"6.6.6.6"), (b"x-forwarded-proto", b"gopher"), (b"x_forwarded_host", b"evil.test"), (b"x-t", b"1")])
