# VBOX-019 attempts

Only VBOX-019 is affected. Two attempts remained before the first run.
One remains before the fixture fix on 2026-12-29.

The no-domain guidance and forward control passed. The first automatic
certificate was signed after correct DNS answers. The client never
confirmed its TLS handshake within 30 seconds. The helper combined
all connection and certificate errors into that timeout. The local
Python 3.14.4 default verification flags include strict X.509 checks.
The release fixture root omits the CA key usage required for that mode.
The owner case stopped at a permission error from the DNS drop rule.

Keep the original controller and ingress build. Use a separate web root
with explicit CA signing usage. Keep strict TLS verification and report
the handshake error code. Record both firewall counters and allow local
permission errors or timeouts. Repeat only the failed automatic sequence
and owner case, including the unobserved privacy checks. Both DNS proofs
are necessary to issue and renew the wildcard in a fresh cluster. Skip
the successful no-domain guidance and forward control.
