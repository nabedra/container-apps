# The one step that is not written yet: the move itself. run.sh sources this file, so it has mx(), mark(),
# observe(), fix() (= the 1.2.4 cluster.sh), $UPD, $E (the three endpoints), $OUT and $KIND (product or
# skip). Return 3 while it is not filled in: the judge then says NOT OBSERVED for sentences (1) to (6).
#
# Fill in, in this order, each `mark` at the moment it names (the judge reads these names):
#
#  move-start        before anything below. Sentence (3) counts from here to `end`.
#  m3 off            docker stop $FIX_PREFIX-m3. The app has no pod there (requires edge=1).
#  update-start      fix source publish $UPD/release-B; fix py start --endpoint ...   (sentence (4) counts from here)
#  two-updated       m1 and m2 report 1.2.6 (poll `nca version` in them, 900 s at most: `py wait` waits for all
#                    three, and m3 is off)
#  after-5min        300 s later, the row's wait; the daemon's leader task runs once a second.
#                    observe one-off
#  m3-on             docker start $FIX_PREFIX-m3; acme_point and acme_trust again (its resolv.conf is rewritten)
#  m3-updated        m3 reports 1.2.6 (900 s at most)
#  both-ours         no new-connection answer of m1 or m2 says Caddy any more; wait up to 600 s from m3-updated,
#                    then 30 s more, and mark it. observe moved
#  cleanup           shorten the clean-up time with its test setting (design C step 10 and 11; NOT KNOWN YET:
#                    a config key or environment variable of the 1.2.6 daemon; it must also end the wait of
#                    step 10, READINGS VING-003 (3), (5)), wait twice that time, mark `cleaned`. observe cleaned
#  end               mark it, then stop_load (run.sh), then the positive control of (4):
#                    py app.py ... --extra c.nca.test after `acme_dns c.nca.test A $IP1`, and acme_log must show
#                    an order for c.nca.test (else "no order" proves nothing about the cluster reaching Pebble).
#
# KIND=second (sentence (6)), a new cluster: before update-start, on m2 overwrite
# /var/lib/nca/caddy/data/caddy/certificates/*/b.nca.test/b.nca.test.key with `echo unusable >` (Caddy
# serves it from memory, READINGS VING-003 (6); do not restart Caddy). Mark `spoiled`. No m3-off part.
# The control `skip` is the same with the build that skips the check.
move() {
    echo "the update step is not filled in"
    return 3
}
