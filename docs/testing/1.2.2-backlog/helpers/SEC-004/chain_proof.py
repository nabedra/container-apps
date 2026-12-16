#!/usr/bin/env python3
"""SEC-004: what impostors a, e and e2 really send, seen from the joiner with openssl (public values only).

For each of those impostors and the real machine 1: the SHA-256 of every certificate in the chain the server sends,
whether the real CA's fingerprint is among them, and the result of `openssl s_client` with the real CA as the only
trust anchor. Also the listing of /var/lib/nca of the joiner as it is on a fresh `nca install`, before any join.
Needs the fixture of setup.sh; run from the repository root with LIVE_PREFIX etc. set.
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import check as c

c.prepare_dirs()
c.pki_setup()
real_fp = c.sha(c.pem_der(c.real_ca_pem()))
(c.WORK / "real-ca.pem").write_text(c.real_ca_pem())
c.sh(["docker", "cp", str(c.WORK / "real-ca.pem"), f"{c.J}:/root/real-ca.pem"])
needles = c.write_needles(None, c.canary())
out = {"real_ca_sha256": real_fp, "servers": {}}


def probe(label, host, port):
    r = c.dx(c.J, "sh", "-c", f"echo | timeout 20 openssl s_client -connect {host}:{port} -showcerts -CAfile /root/real-ca.pem -no-CApath -no-CAstore 2>&1")
    text = r.stdout.decode(errors="replace")
    chain = [c.sha(c.pem_der(b)) for b in c.pem_blocks(text)]
    verdict = [l.strip() for l in text.splitlines() if "Verify return code" in l or "verify error" in l]
    out["servers"][label] = {"address": f"{host}:{port}", "chain_sha256": chain, "real_ca_in_chain": real_fp in chain,
                             "openssl_with_real_ca_only": verdict[:4]}


for key in ("a", "e", "e2"):
    case = c.CASES[key]
    imp = c.Imp(f"chainproof-{key}", "serve", case["port"], case["chain"], None, None, needles)
    probe(f"impostor {key}", c.GW, case["port"])
    imp.stop()
probe("real machine 1", f"{c.SUB}.11", 7400)
needles.unlink()
snap = c.snapshot()
out["fresh_install_state"] = {"files": snap["files"], "identity": snap["identity"], "tables": snap["tables"]}
print(json.dumps(out, indent=1))
