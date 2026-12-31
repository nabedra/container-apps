"""When a bad version got its last request, by the packets, and when its deploy read as failed. Made after the run, beside the record.

    python3 stop-times.py HELPERS OUT      HELPERS: daemon/helpers of 1.3.0-rollouts, OUT: the finished run
"""
import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(sys.argv[1]) / "VROLL-005"))
from judge import Run  # noqa: E402

run = Run.read(Path(sys.argv[2]))
print("case\tdeploy\trequests\tlast_request_s_after_the_first\tread_as_failed_s_after_the_first")
for letter in "efghijk":
    for deploy in run.of(letter):
        times = sorted(row["t"] for row in deploy["got"])
        failed = next(at for at, state, _ in deploy["states"] if state == "failed")
        print(f"{letter}\t{deploy['n']}\t{len(times)}\t{times[-1] - times[0]:.3f}\t{failed - times[0]:.3f}")
