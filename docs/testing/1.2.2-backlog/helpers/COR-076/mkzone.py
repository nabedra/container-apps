#!/usr/bin/env python3
"""COR-076: the zone files of the test authoritative server, and what each query must return.

``mkzone.py DIR`` writes ``example.test.zone`` and ``internal.zone`` into DIR (the committed copies are in
``dns/``; the run uses those). ``analyze.py`` imports EXPECTED, the answer each of the seven queries must
carry according to the zone, so that "equal to the host's answer" cannot hold for two wrong answers.

The large TXT is one record of 8 character-strings of 255 bytes: 2,040 bytes of data, an answer of about
2,100 bytes, over the 512 bytes of a UDP answer without EDNS.
"""
import hashlib
import ipaddress
import os
import sys

BIG_STRINGS = [(hashlib.sha256(f"cor076-big-{i}".encode()).hexdigest() * 4)[:255] for i in range(8)]
INFO_STRINGS = ["v=cor076", "short answer"]
INTERNAL_MARKER = "203.0.113.76"

# (qtype, name) -> (rcode, sorted list of (type, canonical rdata)) in the answer section
EXPECTED = {
    ("A", "www.example.test"): (0, [("A", "192.0.2.10"), ("A", "192.0.2.11")]),
    ("AAAA", "www.example.test"): (0, [("AAAA", str(ipaddress.ip_address("2001:db8::10"))),
                                       ("AAAA", str(ipaddress.ip_address("2001:db8::11")))]),
    ("CNAME", "alias.example.test"): (0, [("CNAME", "www.example.test.")]),
    ("MX", "example.test"): (0, [("MX", "10 mail1.example.test."), ("MX", "20 mail2.example.test.")]),
    ("TXT", "info.example.test"): (0, [("TXT", "|".join(INFO_STRINGS))]),
    ("TXT", "big.example.test"): (0, [("TXT", "|".join(BIG_STRINGS))]),
    ("A", "missing.example.test"): (3, []),
}

EXAMPLE = """$ORIGIN example.test.
$TTL 300
@     IN SOA ns1.example.test. hostmaster.example.test. 2026121601 3600 600 86400 60
@     IN NS  ns1.example.test.
ns1   IN A   192.0.2.53
@     IN MX  10 mail1.example.test.
@     IN MX  20 mail2.example.test.
mail1 IN A   192.0.2.25
mail2 IN A   192.0.2.26
www   IN A   192.0.2.10
www   IN A   192.0.2.11
www   IN AAAA 2001:db8::10
www   IN AAAA 2001:db8::11
alias IN CNAME www.example.test.
info  IN TXT {info}
big   IN TXT {big}
"""

INTERNAL = """$ORIGIN internal.
$TTL 300
@     IN SOA ns1.internal. hostmaster.internal. 2026121601 3600 600 86400 60
@     IN NS  ns1.internal.
ns1   IN A   192.0.2.54
marker IN A  {marker}
"""


def quote(strings):
    return " ".join('"' + s + '"' for s in strings)


def write(directory):
    os.makedirs(directory, exist_ok=True)
    with open(os.path.join(directory, "example.test.zone"), "w") as f:
        f.write(EXAMPLE.format(info=quote(INFO_STRINGS), big=quote(BIG_STRINGS)))
    with open(os.path.join(directory, "internal.zone"), "w") as f:
        f.write(INTERNAL.format(marker=INTERNAL_MARKER))


if __name__ == "__main__":
    write(sys.argv[1])
