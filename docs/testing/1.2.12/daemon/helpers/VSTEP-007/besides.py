"""VSTEP-007, not judged: what "Seen besides" and "Not observed" of its evidence say. 15 minutes at most, one cluster.

    python3 besides.py NCA OUT            a lost and a drained pod of version 1 whose slot also has a pod of version 2,
                                          m4 away and back five times, and new apps after the last one is gone
    python3 besides.py NCA OUT --control  without steps, which 1.2.11 cannot declare: m4 twice, and the new apps
    python3 besides.py NCA OUT --read     only reads a finished OUT again

It uses the parts of check.py. OUT/overlay/ has what m1 and m2 said of WireGuard twice a second (never a private or
preshared key), each handshake message, and a probe of the other machine's gateway.
Exit 10: m1 and m2 had no session for over 3 s after they became peers.
"""
import re
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
# check.py runs when it is imported, so only its parts are read, up to where it reads its arguments.
about = __doc__
text = (HERE / "check.py").read_text().split("\nCLUSTERS = ")[0].replace("Path(__file__).resolve().parent.parent", "Path('.')")
exec(compile(text, str(HERE / "check.py"), "exec"))
from harness import with_parent  # noqa: E402

parser = argparse.ArgumentParser(description=about, formatter_class=argparse.RawDescriptionHelpFormatter)
parser.add_argument("binary")
parser.add_argument("out", type=Path)
parser.add_argument("--control", action="store_true")
parser.add_argument("--read", action="store_true")
options = parser.parse_args()
options.short = False
SOME, HOLD = 15, 20
WATCHED = ("m1", "m2")
times, turns = [], []

SAMPLER = r"""
while :; do
  t=$(date +%s.%N)
  for what in latest-handshakes transfer endpoints allowed-ips; do wg show nca-wg $what | sed "s|^|$t $what |"; done
  echo "$t permitted $(nft list set inet nca_overlay_auth permitted 2>&1 | tr -d '\n\t' | sed 's/expires [0-9a-z]*//g' | tr -s ' ')"
  sleep 0.4
done
"""
HANDSHAKES = "exec tcpdump -l -tt -n -i eth0 'udp port 51820 and udp[8] < 4'"
CHANGES = "exec ip -ts monitor link route address"
PROBE = r"""
use Socket; use IO::Socket::INET; use Errno; $| = 1;
sub now { my $b = "\0" x 16; syscall(228, 0, $b); my ($s, $n) = unpack("qq", $b); $s + $n / 1e9 }
while (1) {
  if (!-e "/run/besides-probe") { select(undef, undef, undef, 0.1); next }
  for my $to (@ARGV) {
    my $t = now();
    my $s = IO::Socket::INET->new(PeerAddr => $to, PeerPort => 80, Timeout => 0.5);
    my $ok = ($s || $!{ECONNREFUSED} || $!{ECONNRESET}) ? 1 : 0;
    printf "%.3f %s %d %.3f\n", $t, $to, $ok, now() - $t;
  }
  select(undef, undef, undef, 0.2);
}
"""


def record(machine, name, *command, text=None):
    """A command on a machine, whose output goes to OUT/overlay/MACHINE-NAME.txt until the cluster is gone."""
    file = open(options.out / "overlay" / f"{machine}-{name}.txt", "w")
    process = subprocess.Popen(["docker", "exec", "-i", f"{cluster.prefix}-{machine}", *command], stdout=file,
                               stderr=subprocess.STDOUT, stdin=subprocess.PIPE, text=True, preexec_fn=with_parent)
    process.stdin.write(text or "")
    process.stdin.close()
    return process


def recorders():
    (options.out / "overlay").mkdir()
    # The bridge of a machine has its gateway's address. WireGuard has no peers while no app needs them.
    gateways = {m: cluster.on(next(o for o in WATCHED if o != m), "sh", "-c",
                              "ip -4 -o addr show nca0 | awk '{print $4}'").stdout.split("/")[0] for m in WATCHED}
    say(f"  the gateways that are probed: {gateways}")
    for m in WATCHED:
        record(m, "wireguard", "sh", "-s", text=SAMPLER)
        record(m, "handshakes", "sh", "-c", HANDSHAKES)
        record(m, "changes", "sh", "-c", CHANGES)
        cluster.on(m, "sh", "-c", "cat >/besides-probe.pl", input=PROBE)
        record(m, "probe", "perl", "/besides-probe.pl", gateways[m])


def probe(on):
    for m in WATCHED:
        cluster.on(m, *(["touch"] if on else ["rm", "-f"]), "/run/besides-probe")


def victim8(part):
    """Neither ingress nor the leader, and with a pod of version 1 in a slot that version 2 has too, best one whose
    pod of version 2 is on another machine."""
    leader, there = cluster.leader(), cluster.containers(part.name)
    new = {c["slot"]: c["machine"] for c in there if c["image"] == "2"}
    found = {m: [(c["slot"], new[c["slot"]]) for c in there if (c["machine"], c["image"]) == (m, "1") and c["slot"] in new]
             for m in ("m4", "m3") if m != leader}
    say(f"  leader {leader}; " + ", ".join(f"v{c['image']} slot {c['slot']} on {c['machine']}" for c in there))
    if not any(found.values()):
        raise RuntimeError(f"no machine has a pod of version 1 in a slot of version 2: {found}")
    machine = max(found, key=lambda m: (any(at != m for _, at in found[m]), len(found[m])))
    lost = [f"image {c['image']} {c['color']} slot {c['slot']}" for c in there if c["machine"] == machine]
    say(f"  {machine} goes with {lost}; its slots with a pod of version 2, and where that is: {found[machine]}")
    part.extra.setdefault("taken away", []).append({"machine": machine, "leader": leader, "pods": lost,
                                                    "slots with version 2, and on which machine": found[machine]})
    return machine


def to_8(part):
    global PODS
    at5 = part.to_5()
    part.deploy("2", GREEN, scale=8)
    PODS = 8
    if not until("8 pods of version 1 and 4 of version 2", 60, lambda: (len(part.ready("1")), len(part.ready("2"))) == (8, 4)):
        raise RuntimeError(f"not 8 and 4: {cluster.status(part.name)}")
    time.sleep(HOLD)
    return at5


def back(number, machine, killed):
    cluster.start(machine)
    now = time.time()
    until("four active machines", 120, lambda: [m["state"] for m in cluster.get("/v3/machines")["items"]] == ["active"] * 4, 0.5)
    times.append({"time": number, "machine": machine, "killed": killed, "back": now, "active": time.time()})
    say(f"  {number}: {machine} was away for {now - killed:.1f} s")


def shares(part, at5, seen):
    during = [r for _, r, _ in part.watch.between(at5, seen)]
    expect("a", part.name, "the share all the time", sorted({str(r.get("share")) for r in during}), ["5"],
           {r.get("share") for r in during} == {5})


def part_kill8():
    global PODS
    with Part("kill8") as part:
        at5 = to_8(part)
        killed = kill(part)
        if not until("8 pods of version 1 are ready", 120, lambda: len(part.ready("1")) >= 8, 0.5):
            say("  FAULT: later than 120 s, the logs are kept")
            until("8 pods of version 1 are ready, ever", 120, lambda: len(part.ready("1")) >= 8, 0.5)
        time.sleep(SOME + 5)
        seen, said = time.time(), part.rollout()
        part.stop()
        judge_healed(part, "a", killed, seen)
        note("a", part.name, "ready pods of version 2, by seconds after the kill", part.counts("2", killed[1], seen))
        shares(part, at5, seen)
        note("a", part.name, "what the status says at the end", {k: said.get(k) for k in ("share", "state", "old", "new")})
        part.no_other("a")
        part.failures(killed[1:3])
        back(1, killed[0], killed[1])
        time.sleep(SOME)
    PODS = 4


def part_drain8():
    global PODS
    with Part("drain8") as part:
        at5 = to_8(part)
        drain = drained(part)
        shares(part, at5, drain[1])
        part.stop()
        judge_drained(part, "a", drain)
        note("a", part.name, "ready pods of version 2, by seconds from 1 s before the drain on", part.counts("2", drain[0] - 1, drain[1]))
        part.no_other("a")
        part.failures()
    PODS = 4


def visited(number):
    """A new app that gets requests at once, as the next part of check.py after a kill."""
    with Part(f"web{number}") as part:
        part.visit()
        time.sleep(20)
        part.stop()
        part.failures()


def m4_away():
    killed = cluster.kill("m4")
    downs.append(("m4", killed))
    time.sleep(3)
    return killed


def part_five():
    """m4 goes and comes back. The first of the five is that of `part_kill8`, and the control has only the next two."""
    visited(1)
    for number in (2, 3):  # no app until 15 s after m4 is back, so no peers either, then a new app with visitors
        back(number, "m4", m4_away())
        time.sleep(SOME)
        visited(number)
    if options.control:
        return
    with Part("web4") as part:  # an app all the time, so that m1 and m2 are peers, and a probe
        time.sleep(5)
        probe(True)
        time.sleep(5)
        for number in (4, 5):
            back(number, "m4", m4_away())
            time.sleep(25)
        probe(False)


def session(machine):
    """What a machine says of its session with the other one of WATCHED: None without the peer, 0 before the first
    handshake, else when that was."""
    said = cluster.on(machine, "sh", "-c", "wg show nca-wg endpoints; wg show nca-wg latest-handshakes").stdout.split("\n")
    rows = [line.split("\t") for line in said if "\t" in line]
    other = cluster.ip(next(o for o in WATCHED if o != machine)) + ":"
    key = next((k for k, v in rows if v.startswith(other)), None)
    return next((int(v) for k, v in rows if k == key and v.isdigit()), None) if key else None


def part_turns():
    """The last app goes and the next one comes, so m1 and m2 drop each other and add each other again."""
    number, limit = 0, 600 if options.control else 870
    while time.time() - began < limit:
        number += 1
        if not until("m1 and m2 are no peers any more", 40, lambda: list(cluster.each(session, WATCHED).values()) == [None, None], 0.2):
            return
        name = f"turn{number}"
        deployment = cluster.deploy(name, image="1", host=f"{name}.test", scale=4)
        peers = met = None
        while time.time() - deployment["at"] < 15 and not met:
            now, both = time.time(), cluster.each(session, WATCHED).values()
            peers = peers or (now if None not in both else None)
            met = now if all(both) else None
        ended = cluster.ended(deployment, 60)
        turns.append({"turn": number, "deployed": deployment["at"], "both have the peer": peers, "both had a handshake": met,
                      "seconds between": round(met - peers, 2) if peers and met else None, "app": ended and ended["state"]})
        say(f"  turn {number}: {turns[-1]['seconds between']} s from the peers to the session")
        cluster.call("DELETE", f"/v3/apps/{name}")


KIND = {148: "first message", 92: "answer", 64: "cookie"}


def clock(t):
    return time.strftime("%H:%M:%S", time.gmtime(t)) + f"{t % 1:.3f}"[1:]


def crossings():
    """Each time that m1 and m2 became peers: OUT/evidence/peers.tsv, and the messages of those that took over 3 s in
    crossed.txt. Returns the lines of the second."""
    messages = []
    for line in (options.out / "overlay" / "m1-handshakes.txt").read_text().split("\n"):
        got = re.match(r"([\d.]+) IP [\d.]+\.1(\d)\.51820 > [\d.]+\.1(\d)\.51820: UDP, length (\d+)", line)
        if got and {got[2], got[3]} == {"1", "2"}:
            messages.append((float(got[1]), f"m{got[2]}", KIND.get(int(got[4]), got[4])))
    known = json.loads((options.out / "evidence" / "times.json").read_text())["turns"]
    starts = [t["deployed"] - 0.2 for t in known]
    # A turn begins with its deploy. Before the turns, 20 s without a message are the end of a group.
    groups = []
    for x in messages:
        turn = sum(at <= x[0] for at in starts)
        if groups and groups[-1][0] == turn and (turn or x[0] - groups[-1][1][-1][0] < 20):
            groups[-1][1].append(x)
        else:
            groups.append((turn, [x]))
    rows, slow = ["turn\tbegan\tms between the first messages of m1 and m2\tseconds to the last answer"], []
    for turn, group in groups:
        first = {m: next((t for t, who, kind in group if who == m and kind == KIND[148]), None) for m in WATCHED}
        apart = f"{abs(first['m1'] - first['m2']) * 1000:.1f}" if all(first.values()) else "-"
        took = group[-1][0] - group[0][0]
        rows.append(f"{turn or '-'}\t{clock(group[0][0])}\t{apart}\t{took:.3f}")
        if took > 3:
            slow.append(f"{f'turn {turn}' if turn else 'before the turns'}, {clock(group[0][0])}: " + ", ".join(
                f"+{(t - group[0][0]) * 1000:.1f} ms {who} {kind}" for t, who, kind in group))
    (options.out / "evidence" / "peers.tsv").write_text("\n".join(rows) + "\n")
    (options.out / "evidence" / "crossed.txt").write_text("\n".join(slow) + "\n")
    new = sum(row.split("\t")[2] != "-" for row in rows[1:])  # a session that is only renewed has one first message
    say(f"m1 and m2 became peers {new} times, {len(slow)} of them without a session for over 3 s")
    return slow


def main():
    global cluster, kept, downs, began
    options.out.mkdir(parents=True)
    kept = options.out / "evidence"
    kept.mkdir()
    downs = []
    room_to_boot()
    began = time.time()
    with Cluster("v007besides", options.binary, options.out / "cluster", machines=4) as cluster:
        (kept / "version.txt").write_text((options.out / "cluster" / "version.txt").read_text())
        Part.victim = victim8
        recorders()
        for part in ([part_five, part_turns] if options.control else
                     [part_kill8, part_five, part_drain8, part_turns]):
            try:
                part()
            except Exception as error:
                traceback.print_exception(error)
                expect("-", part.__name__, "the part ran", repr(error)[:300], "no error", False)
            (kept / "result.json").write_text(json.dumps(results, indent=1) + "\n")
            (kept / "times.json").write_text(json.dumps({"m4": times, "turns": turns}, indent=1) + "\n")


if not options.read:
    with timed():
        main()
found = crossings()
for r in results:
    if not r["ok"]:
        say(f"NOT AS WANTED ({r['criterion']}) {r['part']}: {r['what']}: {r['value']} (wanted {r['wanted']})")
print("\n".join(found))
sys.exit(10 if found else 0)
