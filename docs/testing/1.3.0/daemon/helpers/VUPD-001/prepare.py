"""Adapt the original 1.2.4 scripts in a private directory. Keep their client and analysis rules."""
from pathlib import Path
import shutil
import sys

old, work = map(Path, sys.argv[1:3])
mode = sys.argv[3]


def replace(text, original, new):
    if text.count(original) != 1:
        raise ValueError(f"expected exactly one {original!r}")
    return text.replace(original, new)


def root(text):
    return "".join("ROOT=$CHECK_ROOT\n" if line.startswith("ROOT=") else line
                   for line in text.splitlines(keepends=True))


run = root((old / "run.sh").read_text())
run = replace(run, "W=$HOME/nca127/live-$FIX_PREFIX", "W=$FIX_WORK")
run = replace(run, "UPD=$HOME/nca127/rel/updF", "UPD=$FIX_UPD")
run = replace(run, "$HOME/nca127/rel/f-u1/A-control", "$UPD/control")
run = replace(run, 'rm -rf "$OUT"', 'test ! -e "$OUT" || exit 1')
run = replace(run, 'grep -q \'^982a4fc9\' "$UPD/REF" || die "rel/updF/REF is not 982a4fc9"',
              'test -s "$UPD/REF" || die "no build reference"')
run = replace(run, "--version 1.2.6", "--version 1.3.1")
run = replace(run, "cluster mx m4 nca update status", "cluster mx m1 nca update status")

# The wrapper takes the timed lock. Avoid recording unrelated process arguments and names.
run = run[:run.index("laptop() {")] + "laptop() { uptime; }\n" + run[run.index("sample_load() {"):]
run = run[:run.index('step "wait while 8')] + run[run.index('laptop >"$OUT/laptop-up'):]
run = run[:run.index('"$HOME/nca127/bin/quiet" wait')] + """
while ! awk '{exit !($1 < 8)}' /proc/loadavg; do sleep 5; done
""" + run[run.index('step "counted part starts"'):]

shared = old.parents[1] / "shared"
fixture = work / "shared/final"
fixture.mkdir(parents=True)
for name in ("cluster.sh", "source.sh", "observe.sh"):
    shutil.copyfile(shared / "final" / name, fixture / name)
(fixture / "common.sh").write_text(root((shared / "final/common.sh").read_text()))
clients = (shared / "final/clients.py").read_text()
clients = replace(clients, "        began = time.time()\n        value = cluster.updates.start()",
                  "        mono = time.monotonic()\n        began = time.time()\n        value = cluster.updates.start()")
clients = replace(clients, '"call": "start" if start else "status"', '"mono": mono, "call": "start" if start else "status"')
(fixture / "clients.py").write_text(clients)
run = replace(run, "S=$ROOT/docs/testing/1.2.4/daemon/helpers/shared/final", "S=$FIX_WORK/shared/final")
server = (shared / "source_server.py").read_text()
if mode == "control":
    # Finish the first two overlapping binary transfers together to expose the restart
    # race in the journal. A lone transfer still completes after a bounded wait.
    server = replace(server, "COUNTER = [0]", "COUNTER = [0]\nPAIR = threading.Barrier(2)\nTRANSFERS = 0")
    server = replace(server, "                    self.wfile.write(data)", """
                    if name == "nca-linux-amd64" and sent + len(data) == size:
                        global TRANSFERS
                        with LOCK:
                            TRANSFERS += 1
                            pair = TRANSFERS <= 2
                        if pair:
                            try:
                                PAIR.wait(timeout=3)
                            except threading.BrokenBarrierError:
                                pass
                    self.wfile.write(data)""")
(fixture.parent / "source_server.py").write_text(server)

(work / "run.sh").write_text(run)
join = root((old / "join_old.sh").read_text())
(work / "join_old.sh").write_text(replace(join, "$HOME/nca127/live-$FIX_PREFIX", "$FIX_WORK"))

analysis = (old / "analyze.py").read_text().replace("1.2.5", "1.3.0").replace("1.2.6", "1.3.1")
analysis = replace(analysis, 'endswith("/rel/updF/B")', 'endswith("/B")')
analysis = replace(analysis, 'first_all["wall"] - t_call <= 600', 'first_all["mono"] - start["mono"] <= 600')
analysis = replace(analysis, 'round(first_all["wall"] - t_call, 1)', 'round(first_all["mono"] - start["mono"], 1)')
analysis = replace(analysis, "print(json.dumps(RESULT, indent=1))", """
RESULT.pop("journal_warnings")
RESULT["builds"] = {pathlib.Path(path).name: digest for path, digest in sums.items()}
print(json.dumps(RESULT, indent=1))""")
(work / "analyze.py").write_text(analysis)
