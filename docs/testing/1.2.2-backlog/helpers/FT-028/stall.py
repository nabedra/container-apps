#!/usr/bin/env python3
"""FT-028 stall probe: sleeps 50 ms in a loop and records every oversleep above 200 ms.

    stall.py --out FILE --stop-file STOP        on the host
    (the same loop in Perl, STALL_PERL below, runs inside the ingress machine; ``run.py`` starts both)

One line per oversleep: ``<wall time when it woke> <oversleep in seconds>``; the stalled interval is
[wake - oversleep, wake]. The last line is ``# samples N worst S``. The wall clock is ``time.time()`` of this
host, the same clock as ``load.py`` and ``run.py`` (the machines share its kernel).
"""
import argparse
import os
import time

# The same probe for a machine container, which has Perl (no Time::HiRes) and no Python; it counts time with /proc/uptime (10 ms steps). Arguments: stop file.
STALL_PERL = r"""
use strict; use warnings;
$| = 1;
sub up { open(my $f, '<', '/proc/uptime') or die; my $l = <$f>; close $f; return (split ' ', $l)[0] + 0; }
my ($stop) = @ARGV; my ($n, $worst) = (0, 0);
my $u0 = up(); my $e0 = `date +%s.%N`; chomp $e0; $e0 += 0;   # wall clock = e0 + (uptime - u0), 10 ms steps
while (1) {
    if ($n % 20 == 0 && -e $stop) { last }
    my $t0 = up(); select(undef, undef, undef, 0.05); my $t1 = up();
    my $over = $t1 - $t0 - 0.05; $n++;
    $worst = $over if $over > $worst;
    printf("%.4f %.4f\n", $e0 + ($t1 - $u0), $over) if $over > 0.2;
}
printf("# samples %d worst %.4f\n", $n, $worst);
"""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--stop-file", required=True)
    a = ap.parse_args()
    n, worst = 0, 0.0
    with open(a.out, "w") as f:
        while True:
            if n % 20 == 0 and os.path.exists(a.stop_file):
                break
            t0 = time.perf_counter()
            time.sleep(0.05)
            over = time.perf_counter() - t0 - 0.05
            n += 1
            worst = max(worst, over)
            if over > 0.2:
                f.write(f"{time.time():.4f} {over:.4f}\n")
                f.flush()
        f.write(f"# samples {n} worst {worst:.4f}\n")


if __name__ == "__main__":
    main()
