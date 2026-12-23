#!/usr/bin/env python3
"""SEC-020 on 1.2.5: what is snapshotted of a host's firewall, and when two snapshots are "the same".

Standard library only. A copy of docs/testing/1.2.2-backlog/helpers/SEC-020/fwsnap.py with these changes, made
before any run on 1.2.5: more sections are collected (the operator's table also without `-s` and with rule
handles, the handles of DOCKER-USER, ip6tables, nca's later tables), nca's own tables are recognised as
`daemon/src/install.rs` recognises them (family inet or netdev, name `nca` or `nca_...`), and the parts of the
runner smoke, which is not run on 1.2.5, are left out. The definitions are fixed here before any run.

Snapshot of one host (COLLECT, a bash script run as root on it):
  operfw       `nft -s list table inet operfw`, the operator's table (stateless: no counter values)
  ipt_legacy   `iptables-legacy-save`
  ipt_nft      `iptables-nft-save`
  ruleset      `nft -s list ruleset`
  tables       `nft list tables`
  nca, nca_boot, nca_overlay_auth   `nft -s list table inet NAME` (what nca owns; its own tables)
  listener     `ss -ltnH 'sport = :9999'`

Normalisation of an iptables-save text: lines that start with `#` (version and date comments) are dropped and
the packet and byte counters of the chain headers, `[123:456]`, become `[0:0]`. Nothing else is changed.

How nca's own lines are recognised:
  * nftables: a table of the family inet or netdev named `nca` or starting with `nca_` (`inet nca`, `nca_boot`,
    `nca_overlay_auth`, `nca_meter`, `netdev nca_ports`; the same test as the purge in `daemon/src/install.rs`).
    Nothing else.
  * iptables: exactly the line `-A DOCKER-USER -i <wireguard_device> -o <bridge_device> -m comment --comment
    nca-overlay -j ACCEPT` (final round, `daemon/src/net/mod.rs:1177-1189`; the devices of the node config, default `nca-wg` and `nca0`).

How Docker's own churn is told apart from nca's lines and from a change by nca: Docker adds and removes rules
when a container or a network starts or stops. Those rules name the bridge of the network (`br-<12 hex>`, or `nca0`
for the network nca makes), a `veth` device, or the address of a container. `run.py` first shows, with no nca on the
machine, which lines a container and a network add when they start and that the text is again the first one when they
are gone. CHURN below is the pattern that selects exactly such lines. A "Docker line" of a snapshot is every line of
`iptables-nft-save` (Docker is the only user of the nf_tables variant on these machines besides nca's one line).

"Equal" is byte equality of the text, after the normalisation above, with nca's lines taken out, and for the Docker
text also with the churn lines taken out (the baseline is filtered the same way). In addition the unfiltered Docker
text of a later snapshot must contain every line of the baseline in the same order, and every line it has besides
those must be nca's or churn: anything else is reported as unexplained.
"""
import difflib
import hashlib
import re

COLLECT = r"""
sec() { local n=$1; shift; printf '@@@ BEGIN %s\n' "$n"; "$@" 2>/dev/null; printf '@@@ END %s rc=%d\n' "$n" "$?"; }
sec operfw nft -s list table inet operfw
sec ipt_legacy iptables-legacy-save
sec ipt_nft iptables-nft-save
sec ruleset nft -s list ruleset
sec tables nft list tables
sec nca nft -s list table inet nca
sec nca_boot nft -s list table inet nca_boot
sec nca_overlay_auth nft -s list table inet nca_overlay_auth
sec listener ss -ltnH 'sport = :9999'
sec operfw_plain nft list table inet operfw
sec operfw_handles nft -a -s list table inet operfw
sec du_handles nft -a list chain ip filter DOCKER-USER
sec ip6_nft ip6tables-nft-save
sec ip6_legacy ip6tables-legacy-save
sec nca_meter nft -s list table inet nca_meter
sec nca_ports nft -s list table netdev nca_ports
"""

_SEC = re.compile(r"^@@@ BEGIN (\S+)\n(.*?)^@@@ END \1 rc=(\d+)$", re.S | re.M)


def parse(output):
    """{name: (text, rc)} from the output of COLLECT."""
    return {m.group(1): (m.group(2), int(m.group(3))) for m in _SEC.finditer(output)}


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


_COUNTERS = re.compile(r"\[\d+:\d+\]")


def ipt_norm(text):
    lines = [_COUNTERS.sub("[0:0]", l) for l in text.splitlines() if not l.startswith("#")]
    return "\n".join(lines) + "\n"


def nca_line(wg, br):
    # Final round: the commit that ships marks its rule (`daemon/src/net/mod.rs:1139`, `docs/api/v3.md`
    # "Listening ports"). A line without the comment is the operator's.
    return f"-A DOCKER-USER -i {wg} -o {br} -m comment --comment nca-overlay -j ACCEPT"


def split_nca(text, wg, br):
    """(text without nca's iptables lines, the lines taken out)."""
    mine = nca_line(wg, br)
    keep, taken = [], []
    for l in text.splitlines():
        (taken if l == mine else keep).append(l)
    return "\n".join(keep) + "\n", taken


# Container addresses: .2 to .254 of Docker's default bridge in the fixture (`bip` 10.210.0.1/24), of the pool
# 172.16.0.0/12 (the pools a Docker engine takes its networks from: the first is 172.17.0.0/16, the next network
# 172.18.0.0/16, and so on; also the default bridge on a runner), and the /32 of a
# pod of nca's network (pod CIDR 100.64.0.0/10). The control in `run.py` shows these are the lines Docker writes.
_HOST = r"(?:[2-9]|[1-9][0-9]|1[0-9][0-9]|2[0-4][0-9]|25[0-4])(?![0-9])"
CHURN = re.compile(
    r"\bbr-[0-9a-f]{12}\b|\bnca0\b|\bveth[0-9a-f]+\b"
    r"|(?<![0-9.])10\.210\.0\." + _HOST +
    r"|(?<![0-9.])172\.(?:1[6-9]|2[0-9]|3[01])\.[0-9]+\." + _HOST +
    r"|(?<![0-9.])100\.(?:6[4-9]|[7-9][0-9]|1[01][0-9]|12[0-7])\.[0-9]+\.[0-9]+/32"
)


def is_churn(line, pattern=CHURN):
    """Docker's own churn: the pattern matches, and the line is not in the operator's chain. A line of `DOCKER-USER`
    is never churn: the chain holds the operator's rules and nca's one (the operator's drop of a port from `nca-wg` to
    `nca0` names `nca0`, which the pattern would otherwise take for Docker's)."""
    return bool(pattern.search(line)) and not line.startswith("-A DOCKER-USER ")


def churn_lines(text, pattern=CHURN):
    return [l for l in text.splitlines() if is_churn(l, pattern)]


def drop_churn(text, pattern=CHURN):
    return "\n".join(l for l in text.splitlines() if not is_churn(l, pattern)) + "\n"


def subsequence(small, big):
    """Whether every line of `small` appears in `big`, in the same order."""
    it = iter(big)
    return all(any(l == b for b in it) for l in small)


def docker_compare(base_norm, now_norm, wg, br, pattern=CHURN):
    """Compare the normalised iptables-nft text of a snapshot with the baseline's.

    Returns a dict: stable_equal (bytes of both texts without nca's lines and without churn),
    baseline_kept (every baseline line still there, in order), added (lines not in the baseline: each as
    (line, kind) with kind nca, churn or UNEXPLAINED), removed (baseline lines gone)."""
    now_rest, now_nca = split_nca(now_norm, wg, br)
    base_lines, now_lines = base_norm.splitlines(), now_norm.splitlines()
    sm = difflib.SequenceMatcher(None, base_lines, now_lines, autojunk=False)
    added, removed = [], []
    for tag, a0, a1, b0, b1 in sm.get_opcodes():
        if tag in ("replace", "delete"):
            removed += base_lines[a0:a1]
        if tag in ("replace", "insert"):
            for l in now_lines[b0:b1]:
                kind = "nca" if l == nca_line(wg, br) else ("churn" if is_churn(l, pattern) else "UNEXPLAINED")
                added.append((l, kind))
    return {
        "stable_equal": drop_churn(base_norm, pattern) == drop_churn(now_rest, pattern),
        "baseline_kept": subsequence(base_lines, now_lines),
        "added": added,
        "removed": removed,
        "nca_lines": now_nca,
    }


def docker_user_lines(norm_text):
    """The rule lines of the `DOCKER-USER` chain in `iptables-save` order."""
    return [l for l in norm_text.splitlines() if l.startswith("-A DOCKER-USER ")]


def docker_user_check(base_norm, now_norm, wg, br):
    """The chain `DOCKER-USER` against the baseline's. The comparison treats nca's line like this: it is found by its
    exact text (`-A DOCKER-USER -i <wg> -o <br> -j ACCEPT`) wherever it stands and taken out; what is left must equal
    the baseline's lines of the chain, in the same order (the operator's rules and Docker's own `-j RETURN`).
    Where it stands is judged separately: at most one copy, after every operator line, and (when Docker's chain ends
    with a bare `-j RETURN`, as in Docker up to 27) before that RETURN, where it is reached.
    Returns {"others_equal", "nca_copies", "nca_index", "after_operator", "before_return", "lines", "ok"}."""
    mine = nca_line(wg, br)
    base, now = docker_user_lines(base_norm), docker_user_lines(now_norm)
    rest = [l for l in now if l != mine]
    copies = len(now) - len(rest)
    bare = "-A DOCKER-USER -j RETURN"
    operator = [l for l in base if l != bare]
    idx = now.index(mine) if copies else None
    last_operator = max((now.index(l) for l in operator if l in now), default=-1)
    ret = now.index(bare) if bare in now else None
    r = {
        "others_equal": rest == base,
        "nca_copies": copies,
        "nca_index": idx,
        "after_operator": copies == 0 or idx > last_operator,
        "before_return": copies == 0 or ret is None or idx < ret,
        "lines": now,
    }
    r["ok"] = r["others_equal"] and copies <= 1 and r["after_operator"] and r["before_return"]
    return r


_PRIO = {"raw": -300, "mangle": -150, "dstnat": -100, "filter": 0, "security": 50, "srcnat": 100}


def structure(ruleset):
    """The tables of `nft list ruleset` in listing order, each with its chains in listing order, and for a base
    chain its type, hook, priority and policy: [(header, [chain lines])]."""
    tables, cur = [], None
    for line in ruleset.splitlines():
        m = re.match(r"^table (\S+) (\S+) \{$", line)
        if m:
            cur = (f"table {m.group(1)} {m.group(2)}", [])
            tables.append(cur)
            continue
        m = re.match(r"^\tchain (\S+) \{$", line)
        if m and cur:
            cur[1].append(f"chain {m.group(1)}")
            continue
        m = re.match(r"^\t\ttype (\S+) hook (\S+) priority ([^;]+); policy (\S+);$", line)
        if m and cur and cur[1]:
            cur[1][-1] += f"  type {m.group(1)} hook {m.group(2)} priority {m.group(3)} policy {m.group(4)}"
    return tables


def is_nca_table(header):
    _, family, name = header.split()
    return family in ("inet", "netdev") and (name == "nca" or name.startswith("nca_"))


def structure_text(tables, with_nca=True):
    out = []
    for header, chains in tables:
        if not with_nca and is_nca_table(header):
            continue
        out.append(header)
        out += ["  " + c for c in chains]
    return "\n".join(out) + "\n"


def evaluation_order(tables):
    """Base chains by hook, then priority, then listing order: the order in which the hooks run them."""
    rows = []
    for ti, (header, chains) in enumerate(tables):
        for ci, c in enumerate(chains):
            m = re.match(r"chain (\S+)  type (\S+) hook (\S+) priority (\S+) policy (\S+)", c)
            if not m:
                continue
            p = m.group(4)
            prio = _PRIO.get(p, None)
            if prio is None:
                try:
                    prio = int(p)
                except ValueError:
                    prio = 0
            rows.append((m.group(3), prio, ti, ci, header, m.group(1), p, "nca" if is_nca_table(header) else ""))
    rows.sort(key=lambda r: r[:4])
    return "\n".join(f"{h:12s} prio {p:5d} ({ps:8s}) {hd}  {ch} {mark}".rstrip() for h, p, _, _, hd, ch, ps, mark in rows) + "\n"


def count_rules(table_listing):
    """Rule lines of an `nft list table` text: lines of a chain that are not the chain's own `type ...` line."""
    n = 0
    for line in table_listing.splitlines():
        if line.startswith("\t\t") and not line.lstrip().startswith("type "):
            n += 1
    return n


def handles(listing):
    """The rule handles of an `nft -a list chain` text, in order (rule lines only)."""
    out = []
    for line in listing.splitlines():
        m = re.search(r"# handle (\d+)$", line)
        if m and line.startswith("\t\t") and not line.lstrip().startswith("type "):
            out.append(int(m.group(1)))
    return out


# ---------------------------------------------------------------------------------------------------------------
# Used by smoke.py (the runner). run.py has its own copy of these definitions for the live machines.
OPERATOR_TABLE = """\
table inet operfw
delete table inet operfw
table inet operfw {
	chain input {
		type filter hook input priority filter; policy accept;
		ct state established,related accept
		iifname "lo" accept
%s		udp dport 1900 drop
	}
	chain output {
		type filter hook output priority filter; policy accept;
		ip daddr 192.0.2.99 drop
	}
}
"""
LEGACY_RULES = [
    ["-A", "INPUT", "-p", "tcp", "--dport", "9997", "-j", "DROP"],
    ["-A", "INPUT", "-s", "203.0.113.0/24", "-j", "DROP"],
    ["-A", "INPUT", "-p", "udp", "--dport", "1900", "-j", "REJECT"],
]


def _structure_others(ruleset):
    """Tables and chains of everything that is not nca's; a chain whose name holds a Docker bridge is Docker's churn."""
    out = []
    for header, chains in structure(ruleset):
        if is_nca_table(header):
            continue
        out.append(header)
        out += ["  " + c for c in chains if not CHURN.search(c.split()[1])]
    return "\n".join(out) + "\n"


def _order_others(ruleset):
    return "".join(l + "\n" for l in evaluation_order(structure(ruleset)).splitlines() if not l.endswith(" nca"))


def compare(base, sec, wg, br):
    """A snapshot (the dict of `parse`) against the baseline's: the booleans the checks are made of."""
    dn = docker_compare(ipt_norm(base["ipt_nft"][0]), ipt_norm(sec["ipt_nft"][0]), wg, br)
    dl = docker_compare(ipt_norm(base["ipt_legacy"][0]), ipt_norm(sec["ipt_legacy"][0]), wg, br)
    unexplained = [l for l, k in dn["added"] + dl["added"] if k == "UNEXPLAINED"]
    du = docker_user_check(ipt_norm(base["ipt_nft"][0]), ipt_norm(sec["ipt_nft"][0]), wg, br)
    legacy_strict = ipt_norm(sec["ipt_legacy"][0]) == ipt_norm(base["ipt_legacy"][0])
    # The legacy text is compared byte for byte. Only when Docker itself keeps its chains there (a host whose
    # `iptables` is the legacy variant) are Docker's churn lines taken out, as for the nf_tables variant.
    legacy_has_docker = any(l.startswith(":DOCKER") for l in base["ipt_legacy"][0].splitlines())
    legacy_ok = legacy_strict or (legacy_has_docker and dl["stable_equal"] and dl["baseline_kept"] and not dl["removed"])
    r = {
        "operator_table": all(sec[k] == base[k] for k in ("operfw", "operfw_plain", "operfw_handles")),
        "ip6tables": all(drop_churn(ipt_norm(sec[k][0])) == drop_churn(ipt_norm(base[k][0]))
                         for k in ("ip6_nft", "ip6_legacy")),
        "legacy_iptables": legacy_ok,
        "docker_chains": dn["stable_equal"] and dn["baseline_kept"] and not dn["removed"] and not unexplained,
        "docker_user": du["ok"],
        "ruleset_tables_chains": _structure_others(sec["ruleset"][0]) == _structure_others(base["ruleset"][0]),
        "hook_order": _order_others(sec["ruleset"][0]) == _order_others(base["ruleset"][0]),
        "listener": ":9999" in sec["listener"][0],
    }
    r["all"] = all(r.values())
    r["info"] = {
        "nca_tables": [n for n in ("nca", "nca_boot", "nca_overlay_auth", "nca_meter", "nca_ports") if sec[n][1] == 0],
        "nca_iptables_lines": dn["nca_lines"] + dl["nca_lines"],
        "docker_added_churn": sum(1 for _, k in dn["added"] + dl["added"] if k == "churn"),
        "docker_added_unexplained": unexplained,
        "docker_removed": dn["removed"] + dl["removed"],
        "docker_user": du,
        "legacy_strict_equal": legacy_strict,
        "legacy_has_docker_chains": legacy_has_docker,
        "operator_rules": count_rules(sec["operfw"][0]),
        "legacy_input_rules": sum(1 for l in sec["ipt_legacy"][0].splitlines() if l.startswith("-A INPUT ")),
    }
    return r
