"""Sentence (4): 100,000 mutated requests from a seeded generator, and after each 1,000 a control request.

fuzz.py OUT CA IP CONTAINER [COUNT]. Request i depends on the seed, i and the fixed set only."""

import asyncio, base64, hashlib, json, random, subprocess, sys, threading, time

import cases, wire

SEED = 1001
TOKENS = [b"\r\n", b"\n", b"\r", b"\0", b" ", b"\t", b":", b"\r\n\r\n", b"Host: x\r\n", b"Host: plain.test\r\n", b"Content-Length: 5\r\n",
          b"Content-Length: 99999999999999999999\r\n", b"Transfer-Encoding: chunked\r\n", b"0\r\n\r\n", b"ffffffff\r\n", b"Connection: upgrade\r\n",
          b"Upgrade: websocket\r\n", b"Expect: 100-continue\r\n", b"HTTP/1.1", b"HTTP/2.0", b"%", b"%00", b"../", b"\xff\xfe", b";", b",", b"=", b"-1",
          b"\x16\x03\x01", b"GET / HTTP/1.1\r\n", b"*", b"@", b"[", b"\x7f"]


def small(case):
    data = case["data"]
    if isinstance(data, list):
        data = b"".join(p for p in data if isinstance(p, bytes))
    if case.get("pod_fail") or len(data) >= 20000 or any(x in data for x in (b"__do=slow", b"__do=big", b"__do=sse", b"__do=refuse")):
        return None
    return data


H1 = [(c, d) for c in cases.H1 if not c.get("only_tls") and (d := small(c)) is not None]
H2 = [c for c in cases.H2 if not c.get("pod_fail") and len(c.get("body") or b"") < 70000 and sum(len(k) + len(v) for k, v in c["headers"]) < 20000
      and not any(x in v for _, v in c["headers"] for x in (b"__do=slow", b"__do=big", b"__do=sse"))]


def mutate(rng, data):
    data = bytearray(data)
    for _ in range(rng.choice((1, 1, 1, 2, 2, 3, 5))):
        kind, at = rng.randrange(10), rng.randrange(len(data) + 1)
        if kind == 0 and data:
            data[at % len(data)] ^= 1 << rng.randrange(8)
        elif kind == 1 and data:
            data[at % len(data)] = rng.randrange(256)
        elif kind == 2:
            del data[at:at + rng.choice((1, 2, 4, 16, 200))]
        elif kind == 3:
            data[at:at] = data[at:at + rng.choice((2, 10, 60))] * rng.choice((1, 2, 30))
        elif kind in (4, 5, 6):
            data[at:at] = rng.choice(TOKENS)
        elif kind == 7:
            del data[at:]
        elif kind == 8:
            data[at:] = H1[rng.randrange(len(H1))][1][rng.randrange(40):]
        else:
            data[at:at] = bytes([rng.choice((0, 10, 13, 32, 65, 255))]) * rng.choice((100, 5000, 70000 if rng.random() < 0.05 else 300))
    return bytes(data)


def make(i):
    """(transport, bytes) of request i."""
    rng = random.Random("%d:%d" % (SEED, i))
    kind = rng.choices(("h1", "h1tls", "h2"), (6, 2, 2))[0]
    if kind != "h2":
        case, data = H1[rng.randrange(len(H1))]
        return kind, mutate(rng, wire.fill(data, kind == "h1tls", "10.0.0.1"))
    case = H2[rng.randrange(len(H2))]
    body = case.get("body")
    frames = wire.header_frames(1, wire.block(case["headers"]), body is None)
    if body is not None:
        frames += wire.frame(0, 1, 1, body[:16000])
    if rng.random() < 0.5:  # the fields, then framed correctly: reaches the request checks
        head = mutate(rng, wire.block(case["headers"]))
        frames = wire.header_frames(1, head, body is None) + (wire.frame(0, 1, 1, body[:16000]) if body is not None else b"")
    else:  # the frames themselves
        frames = mutate(rng, frames)
    preface = wire.PREFACE if rng.random() < 0.97 else mutate(rng, wire.PREFACE)
    return kind, preface + frames


async def send(ip, ctx, kind, data):
    try:
        if kind == "h1":
            r, w = await asyncio.wait_for(asyncio.open_connection(ip, 80), 10)
        else:
            r, w = await asyncio.wait_for(asyncio.open_connection(ip, 443, ssl=ctx[kind], server_hostname="tls.test"), 10)
        try:
            w.write(data)
            if kind == "h1":
                w.write_eof()
            end = time.monotonic() + (1.0 if kind == "h1" else 0.15)
            while time.monotonic() < end:
                if not await asyncio.wait_for(r.read(65536), max(0.01, end - time.monotonic())):
                    break
        finally:
            w.transport.abort()
        return "ok"
    except asyncio.TimeoutError:
        return "waited"
    except (OSError, ConnectionError) as e:
        return type(e).__name__


def controls(ip, ca):
    out = []
    data = b"GET /control HTTP/1.1\r\nHost: {H}\r\n\r\n"
    for tls in (False, True):
        try:
            a = wire.exchange(ip, 443 if tls else 80, {"id": "control", "data": data, "wait": 10}, tls, ca)
            out.append(a["responses"][0]["status"])
        except Exception as e:
            out.append(type(e).__name__)
    try:
        a = wire.h2_exchange(ip, {"headers": cases.hdrs(path=b"/control"), "wait": 10}, ca)
        out.append(a["responses"][0]["status"])
    except Exception as e:
        out.append(type(e).__name__)
    return out


def processes(machine):
    listed = subprocess.run(["docker", "exec", machine, "ps", "-eo", "pid,comm,args"], capture_output=True, text=True).stdout
    return sorted(l.strip()[:120] for l in listed.splitlines() if l.split()[1:2] in (["nca"], ["caddy"], ["coredns"]))


def follow(machine, counted):
    listed = subprocess.run(["docker", "exec", machine, "docker", "ps", "-q", "--filter", "label=nca.alloc"], capture_output=True, text=True).stdout.split()
    for cid in listed:
        p = subprocess.Popen(["docker", "exec", machine, "docker", "logs", "-f", "--tail", "0", cid], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)

        def read(p=p):
            for line in p.stdout:
                if b'"ev":"head"' not in line:
                    continue
                counted["heads"] += 1
                if b'"bad":[]' not in line:
                    counted["bad"] += 1
                    if len(counted["examples"]) < 20:
                        counted["examples"].append(line.decode("latin1")[:600])

        threading.Thread(target=read, daemon=True).start()


async def main():
    out, ca, ip, machine = sys.argv[1:5]
    total = int(sys.argv[5]) if len(sys.argv) > 5 else 100_000
    ctx = {"h1tls": wire.context(ca, ["http/1.1"]), "h2": wire.context(ca, ["h2"])}
    before, counted = processes(machine), {"heads": 0, "bad": 0, "examples": []}
    follow(machine, counted)
    digest, results, control, start = hashlib.sha256(), {}, [], time.monotonic()
    gate = asyncio.Semaphore(200)

    async def one(kind, data):
        async with gate:
            r = await send(ip, ctx, kind, data)
            results[r] = results.get(r, 0) + 1

    for first in range(0, total, 1000):
        batch = [make(i) for i in range(first, min(first + 1000, total))]
        for kind, data in batch:
            digest.update(kind.encode() + len(data).to_bytes(4, "big") + data)
        await asyncio.gather(*(one(k, d) for k, d in batch))
        answers = await asyncio.get_running_loop().run_in_executor(None, controls, ip, ca)
        control.append(answers)
        if answers != [200, 200, 200] or first % 10000 == 0:
            print(time.strftime("%H:%M:%S"), "sent", first + len(batch), "control", answers, results, flush=True)
        if sum(a != [200, 200, 200] for a in control) >= 5:
            break
    time.sleep(2)
    after = processes(machine)
    journal = subprocess.run(["docker", "exec", machine, "sh", "-c", "journalctl -u 'nca*' --no-pager | grep -ciE 'panicked|segfault'; "
                              "for c in $(docker ps -aq --filter name=nca-caddy); do docker logs $c 2>&1 | grep -cE '^panic|fatal error'; done"],
                             capture_output=True, text=True).stdout.split()
    failed = [(i * 1000 + 1000, a) for i, a in enumerate(control) if a != [200, 200, 200]]
    sent, panics = sum(results.values()), sum(map(int, journal))
    result = {"seed": SEED, "sent": sent, "generator_sha256": digest.hexdigest(), "seconds": round(time.monotonic() - start), "outcomes": results,
              "controls": len(control), "controls_failed": failed, "processes_before": before, "processes_after": after, "panics": panics,
              "pod_heads": counted["heads"], "pod_heads_malformed": counted["bad"], "examples": counted["examples"]}
    with open(out + "/fuzz.json", "w") as f:
        json.dump(result, f, indent=1)
    serving = any(" ingress " in p or "caddy" in p for p in before)
    ok = sent == total and not failed and before == after and serving and not panics
    print("%s (4) %d mutated requests (seed %d, sha %s) in %d s: %d of %d control rounds not all 200; processes %s; panics %d" % (
        "PASS" if ok else "FAIL", sent, SEED, digest.hexdigest()[:12], result["seconds"], len(failed), len(control),
        "unchanged" if before == after else "CHANGED", panics))
    print("%s (3) of %d heads the pods got in that run, %d were malformed" % ("PASS" if not counted["bad"] else "FAIL", counted["heads"], counted["bad"]))
    sys.exit(0 if ok and not counted["bad"] else 1)


if __name__ == "__main__":
    asyncio.run(main())
