#!/usr/bin/env python3
"""RES-004, observations apart from the record, on the cluster that ``run.py`` left (m1, m2, m3 joined again with a pod,
m4 with a pod). Usage: ``extra.py OUT_DIR`` (the directory of the run.py run; the output goes to OUT_DIR/extra).
Not part of the pass criteria; everything here is reported as observed.

  A. Leave without a drain. The machine that left the cluster in run.py had been drained first, so its pods were gone and
     m1 and m2 had dropped its entries before the removal committed (run.log). Here m3 (a pod on it, reached by c1 and c2)
     leaves with `nca machine leave` only, and the entries of its block on m1 and m2 are polled as in run.py. Then
     `nca uninstall --purge` on m3, compared with the snapshot before the install.
  B. `nca uninstall --purge` on a machine that did not leave (m4, a pod on it): what the uninstall's own teardown removes.
"""
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
BASE = os.path.abspath(sys.argv[1])
sys.argv = [sys.argv[0], os.path.join(BASE, "extra"), "product"]
sys.path.insert(0, HERE)
import run  # noqa: E402
from run import live, say, check, snap, nca_json, sh, parse_poll, fetch, Cluster  # noqa: E402


def main():
    say("uptime at start:", run.uptime())
    cluster = Cluster(f"https://{live.ip_of('m2')}:7400", api_key=live.api_key())
    ms = {m.address.split(":")[0]: m for m in cluster.machines.list()}
    m3 = ms[live.ip_of("m3")]
    say(f"m3 is machine {m3.id}, state {m3.state}")
    with open(os.path.join(BASE, "snap", "m3-0-before-install.txt")) as f:
        s0 = run.parse_snap(f.read())
    own = run.block_of("m3")
    prefix = own.split("/")[0].rsplit(".", 1)[0] + "."
    pub = live.mx("m3", "wg", "show", "nca-wg", "public-key").strip()
    say(f"m3's block {prefix}0/24")
    run.M3 = m3.id
    s1 = snap("m1", "A0-before"), snap("m2", "A0-before")
    run.start_pollers(prefix, pub)
    time.sleep(5)
    t_leave = time.time()
    r = sh(["docker", "exec", live.container("m3"), "nca", "--json", "machine", "leave"], timeout=600)
    say(f"leave on m3 without a drain: exit {r.returncode} after {time.time() - t_leave:.1f} s; {r.stdout.strip()[:200]}")
    live.wait_until("m3 gone from the machine list", lambda: m3.id not in run.machine_ids(cluster), 180, every=1)
    t_gone = time.time()
    time.sleep(run.WINDOW_AFTER_COMMIT)
    events = nca_json("m1", "events", "--types", "machine.*", "--limit", "200")["items"]
    left = [e for e in events if e["type"] == "machine.left" and e.get("machine_id") == m3.id]
    commit = left[0]["timestamp"] / 1000.0 if left else t_gone
    say(f"machine.left events for m3: {len(left)}; commit {commit:.3f}; leave call at {t_leave - commit:+.3f} s from the commit; record seen gone {t_gone - commit:+.3f} s")
    run.stop_pollers()
    for m in ("m1", "m2"):
        text = fetch(m, "/tmp/res004-poll.log")
        with open(os.path.join(run.OUT, f"poll-{m}.log"), "w") as f:
            f.write(text)
        rows = parse_poll(text)
        win = [x for x in rows if commit - 10 <= x["t"] <= commit + 40]
        gaps = [b["t"] - a["t"] for a, b in zip(win, win[1:])] or [999.0]
        present = lambda x: x["R"] > 0 or x["W"] > 0 or x["K"] > 0 or x["N"] > 0
        before = [x for x in rows if x["t"] < t_leave]
        last_present = max((x["t"] for x in rows if present(x)), default=None)
        zero_from = next((x["t"] for x in rows if x["t"] >= (last_present or 0) and not present(x)), None)
        nft_last = max((x["t"] for x in rows if x["T"] > 0), default=None)
        rel = lambda v: "none" if v is None else f"{v - commit:+.3f} s"
        say(f"{m}: {len(rows)} samples, longest gap in the window {max(gaps):.3f} s; before the leave call {len(before)} samples, entries present in {sum(1 for x in before if present(x))}; "
            f"last sample with an entry {rel(last_present)} from the commit; first sample with none and none later {rel(zero_from)}; last nftables line for the block {rel(nft_last)}")
        check(f"A {m}: entries for m3's block were present before the leave call (all {len(before)} samples)", bool(before) and all(x["R"] > 0 and x["W"] > 0 and x["K"] > 0 for x in before), "", judged=False)
        check(f"A {m}: no route, allowed-ips, peer or neighbour entry for the block within 30 s of the commit and none returns until +45 s", zero_from is not None and zero_from - commit <= 30
              and all(not present(x) for x in rows if x["t"] >= zero_from), f"first all-zero sample {rel(zero_from)}", judged=False)
    s3 = snap("m3", "A1-after-leave")
    run.after_uninstall_checks(s0, s3, prefix, tag="A after leave (before uninstall)", judged=False)
    r = sh(["docker", "exec", live.container("m3"), "nca", "uninstall", "--purge"], timeout=600)
    say(f"A uninstall --purge on m3: exit {r.returncode}\n{r.stdout.strip()[:800]}")
    s4 = snap("m3", "A2-after-uninstall")
    run.after_uninstall_checks(s0, s4, prefix, tag="A after uninstall", judged=False)

    # B: uninstall --purge on a machine that did not leave
    say("---- B: uninstall --purge on m4, which did not leave")
    b0 = snap("m4", "B0-joined")
    r = sh(["docker", "exec", live.container("m4"), "nca", "uninstall", "--purge"], timeout=600)
    say(f"B uninstall --purge on m4: exit {r.returncode} after the call\n{r.stdout.strip()[:1500]}\n{r.stderr.strip()[:300]}")
    b1 = snap("m4", "B1-after-uninstall")
    names = b1["link-names"].split()
    check("B m4 after uninstall: no nca0, no nca-wg", "nca0" not in names and "nca-wg" not in names, " ".join(names), judged=False)
    check("B m4 after uninstall: no Docker network nca", "nca" not in [l.split()[0] for l in b1["docker-networks"].splitlines()], b1["docker-networks"].replace("\n", " | "), judged=False)
    check("B m4 after uninstall: no inet nca* table", "nca" not in b1["nft-tables"], b1["nft-tables"].replace("\n", " | "), judged=False)
    check("B m4 after uninstall: no container", b1["docker-containers"].strip() == "", repr(b1["docker-containers"]), judged=False)
    check("B m4 after uninstall: no nca-wg in the iptables rules", "nca-wg" not in b1["iptables-save"] + b1["iptables-DOCKER-USER"], "", judged=False)
    check("B m4 after uninstall: no route towards 100.64.x.x", "100.64." not in b1["routes4-all"], b1["routes4-all"].replace("\n", " | "), judged=False)
    check("B m4 after uninstall: no unit, no /var/lib/nca /etc/nca /run/nca", "inactive" in b1["units"] and all("No such file" in l for l in b1["files-nca"].splitlines() if l.strip()), "", judged=False)
    with open(os.path.join(run.OUT, "checks.json"), "w") as f:
        json.dump(run.CHECKS, f, indent=1)
    say("uptime at the end:", run.uptime())


if __name__ == "__main__":
    main()
