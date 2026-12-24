"""Judges the OBS lines of the 1.2.5 check by the table of its EXPECTED.md."""
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "shared-older"))
import lines  # noqa: E402

out = Path(sys.argv[1])


def read(mode):
    try:
        return (out / f"transcript-{mode}.txt").read_text(errors="replace")
    except OSError:
        return ""


text = read("check")


def first(pattern, where=None):
    return re.search(pattern, text if where is None else where, re.M)


def judge(sentence, pattern, ok, number=None):
    """ok gets the match's groups; nothing matched is NOT OBSERVED."""
    found = first(pattern)
    if not found:
        lines.line("NOT OBSERVED", sentence, "no observation in the transcript")
    else:
        lines.check(bool(ok(*found.groups())), sentence, (number or found.group(0))[:300])


judge("(1a) nca setup with no option exits 0 within 60 s",
      r"^OBS \(1a\) nca setup exit (\d+) after ([\d.]+) s.*$", lambda rc, s: rc == "0" and float(s) <= 60)
judge("(1b) cluster status shows the host name as the cluster's",
      r"^OBS \(1b\) cluster status name line:(.*)$", lambda name: "vset-first" in name)
judge("(1c) ... and the address of the default route with port 7400 as the machine's",
      r"^OBS \(1c\) this machine .*':7400[^']*': (\d+)$|^OBS \(1c\) this machine .*:7400': (\d+)$",
      lambda a, b: int(a or b) >= 1)
judge("(1d) the printed admin key works from another machine",
      r"^OBS \(1d\) with the printed key, from m4: exit (\d+)", lambda rc: rc == "0")
for m in ("m2", "m3"):
    judge(f"(2a) nca join on {m}, no command before it, exits 0", rf"^OBS \(2a\) nca join on {m} exit (\d+)",
          lambda rc: rc == "0")
judge("(2b) scale=3 has a ready pod on each machine",
      r"^OBS \(2b\) (\d+) pods, (\d+) ready, ready pods on (\d+) different machines.*$",
      lambda p, r, d: (p, r, d) == ("3", "3", "3"))
judge("(3a) nca join with a used token exits nonzero and names the cause",
      r"^OBS \(3a\) nca join with a used token: exit (\d+), message: ((?:(?!^units:).*\n?){1,4})",
      lambda rc, msg: rc != "0" and "token" in msg.lower())
judge("(3b, as READINGS has it) nca setup with nft missing exits nonzero and names the cause",
      r"^OBS \(3b\) nca setup without nft: exit (\d+), message: ((?:(?!^units:).*\n?){1,4})",
      lambda rc, msg: rc != "0" and re.search(r"\bnft\b", msg))
for what in ("join", "setup"):
    judge(f"(3c) the failed {what} leaves no unit, no data directory and no container",
          rf"^OBS \(3c\) after the {what}: (.*)$", lambda said: said.startswith("nothing differs"))
judge("(4a) uninstall then setup on m2: exit 0", r"^OBS \(4a\) nca setup on m2 exit (\d+)", lambda rc: rc == "0")
judge("(4a) ... active again within 60 s", r"^OBS \(4a\) m1 shows m2 as \[(\w+)\] ([\d.]+) s.*$",
      lambda state, s: state == "active" and float(s) <= 60)
judge("(4b) with the same machine ID", r"^OBS \(4b\) m2 id before (\S+) after (\S+); machines before (\d+) after (\d+)",
      lambda a, b, c, d: a == b and c == d == "3")
judge("(4c) its container kept its ID and start time",
      r"^OBS \(4c\) .*before against between: (\w+); before against after: (\w+)", lambda a, b: a == b == "equal")
judge("(5) restore exits 0", r"^OBS \(5\) restore exit (\d+)", lambda rc: rc == "0")
judge("(5) ... and lists the app", r"^OBS \(5\) apps on m5 with id \S+: (\d+) line", lambda n: int(n) >= 1)
codes = re.findall(r"^OBS \(6a\) \[(m\d)\] nca (.*?): exit (\d+): (.*)$", text, re.M)
bare = [(m, c, rc, msg) for m, c, rc, msg in codes if c in ("install", "init")]
lines.check(None if len(bare) < 4 else all(rc != "0" and "unrecognized subcommand" in msg for _, _, rc, msg in bare),
            "(6a) nca install and nca init exit nonzero as unknown commands",
            "; ".join(f"{m} {c} exit {rc}" for m, c, rc, _ in bare))
judge("(6b) neither name in nca --help", r"^OBS \(6b\) occurrences of 'nca install' or 'nca init' in nca --help: (\d+)",
      lambda n: n == "0")
listed = first(r"^OBS \(6b\) command names listed: (.*)$")
lines.check(None if not listed else not {"install", "init"} & set(listed.group(1).split()),
            "(6b) ... nor in its command list", listed.group(1) if listed else "no list")
judge("(6c) neither name in a message of the binary (strings)",
      r"^OBS \(6c\) strings: .*not followed by a letter or '-': (\d+);.*$", lambda n: n == "0")
control = read("control")
exits = dict(re.findall(r"^OBS \(2a\) nca join on (m\d) exit (\d+)", control, re.M))
lines.check(None if len(exits) < 2 else all(rc != "0" for rc in exits.values()),
            "control: a build whose join does not install the daemon fails (2)", f"nca join exits {exits}")
lines.end()
