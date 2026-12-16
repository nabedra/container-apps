#!/usr/bin/env python3
"""COR-025: every command of `nca --help`, recursively, compared with the table "Command line" of docs/api/v3.md.

    python3 -I commands.py --bin ~/nca123/rel/nca-62699a1a --doc docs/api/v3.md [--out DIR]

The record counts the commands of the CLI reference. Since 1.2.2 the reference is the section "Command line" of
`docs/api/v3.md` (pull request 275): "The table lists every command that `nca --help` shows". The 1.1.0 set (the table of
`docs/api/v2.md` section 17, which the record's text calls the CLI reference) is older than the product and is no longer
the reference that counts; it is listed here for information only (`V2_INFO`, not part of the verdict).

A command path is the words that lead to a command that does what it says: `app logs`, `job run cancel`.
`daemon` and `convert-state` are hidden from `--help` and are not listed by it; the v3.md table does not list them either.

The comparison is by script, in both directions: the same names, and the same number.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path


def words(s: str):
    return tuple(s.split())


# docs/api/v2.md section 17 (nca 1.1.0), for information only.
_V2 = """
install | uninstall | start | stop | restart | logs | version | daemon | status | init | join
context add | context use | context list
cluster status | cluster resources | cluster backup | cluster restore-authority
events
webhook create | webhook list | webhook update | webhook delete | webhook test | webhook deliveries
machines | machine get | machine label | machine drain | machine remove | machine invite | machine leave
apps | app get | app status | app pods | app history | app logs | app start | app stop | app restart | app remove | app rollback | app deploy
crons | cron get | cron deploy | cron remove | cron pause | cron resume | cron trigger | cron runs
cron run get | cron run cancel | cron run logs
token create | token list | token revoke
secret set | secret rotate | secret list | secret get | secret remove
registry set | registry list | registry get | registry remove | registry test
connection list | connection get | connection remove | connection deploy
volumes | volume status
usage | costs
prices get | prices deploy | prices remove
"""


def parse(block: str):
    out = set()
    for line in block.strip().splitlines():
        for part in line.split("|"):
            part = part.strip()
            if part:
                out.add(words(part))
    return out


V2_INFO = parse(_V2)


# ---------------------------------------------------------------- the table of v3.md


def v3_table(doc: Path):
    """The command paths of the table under the heading `## Command line`: {path: the first cell as written}.

    A row is `| `nca <words> <arguments>` | <what it calls> |`. The words of the command are the leading words that are
    plain lower-case names (`machine-scale`, `local-webhook` included); the arguments start at the first word that is
    not (an upper-case placeholder, `[`, `-f`, `<`).
    """
    text = doc.read_text()
    m = re.search(r"^## Command line\s*$", text, re.M)
    if not m:
        raise SystemExit(f"{doc}: no section '## Command line'")
    rest = text[m.end():]
    nxt = re.search(r"^## ", rest, re.M)
    section = rest[: nxt.start()] if nxt else rest
    rows, seen = {}, []
    for line in section.splitlines():
        row = re.match(r"^\|\s*`(nca [^`]*)`\s*\|", line)
        if not row:
            continue
        cell = row.group(1)
        path = []
        for w in cell.split()[1:]:
            if re.fullmatch(r"[a-z][a-z0-9-]*", w):
                path.append(w)
            else:
                break
        if not path:
            raise SystemExit(f"{doc}: cannot read a command from {cell!r}")
        seen.append((tuple(path), cell))
        rows[tuple(path)] = cell
    dup = sorted({" ".join(p) for p, _ in seen if sum(1 for q, _ in seen if q == p) > 1})
    return rows, len(seen), dup


# ---------------------------------------------------------------- recursive --help


def run_help(binary: str, path: tuple) -> str:
    r = subprocess.run([binary, *path, "--help"], capture_output=True, text=True, timeout=30)
    if r.returncode != 0:
        raise SystemExit(f"{binary} {' '.join(path)} --help exited {r.returncode}: {r.stderr[:200]}")
    return r.stdout


def parse_help(text: str):
    """(subcommands as [(name, description)], options as [flag names])."""
    subs, opts, section = [], [], None
    for line in text.splitlines():
        if re.match(r"^[A-Z][A-Za-z ]*:$", line):
            section = line[:-1]
            continue
        if section == "Commands" and line.startswith("  ") and line.strip():
            m = re.match(r"^  (\S+)\s*(.*)$", line)
            if m and not line.startswith("    "):
                subs.append((m.group(1), m.group(2)))
        elif section == "Options" and line.startswith("  "):
            m = re.match(r"^\s+(?:-\w, )?(--[a-z0-9-]+)", line)
            if m and m.group(1) not in opts:
                opts.append(m.group(1))
    return subs, opts


def enumerate_cli(binary: str):
    """All commands of the binary: {path: {"leaf": bool, "options": [...], "about": str}} and the aliases found."""
    found, aliases = {}, {}

    def visit(path, about):
        text = run_help(binary, path)
        subs, opts = parse_help(text)
        subs = [(n, d) for n, d in subs if n != "help"]
        for m in re.finditer(r"\[alias(?:es)?: ([^\]]+)\]", text):
            aliases[path] = m.group(1)
        found[path] = {"leaf": not subs, "options": [o for o in opts if o not in ("--help", "--version", "--json", "--context")],
                       "about": about}
        for name, d in subs:
            for m in re.finditer(r"\[alias(?:es)?: ([^\]]+)\]", d):
                aliases[(*path, name)] = m.group(1)
            visit((*path, name), re.sub(r"\s*\[alias.*$", "", d))

    top = run_help(binary, ())
    subs, _ = parse_help(top)
    for name, d in subs:
        if name == "help":
            continue
        for m in re.finditer(r"\[alias(?:es)?: ([^\]]+)\]", d):
            aliases[(name,)] = m.group(1)
        visit((name,), re.sub(r"\s*\[alias.*$", "", d))
    return found, aliases


def fmt(p):
    return " ".join(p)


def compare(binary: str, doc: Path):
    found, aliases = enumerate_cli(binary)
    leaves = {p for p, v in found.items() if v["leaf"]}
    groups = {p for p, v in found.items() if not v["leaf"]}
    table, rows_n, dup = v3_table(doc)
    ref = set(table)
    res = {"binary": binary, "doc": str(doc), "leaf_count": len(leaves), "leaves": sorted(fmt(p) for p in leaves),
           "groups_without_command_of_their_own": sorted(fmt(p) for p in groups), "aliases": {fmt(k): v for k, v in aliases.items()}}
    res["V3"] = {"reference_count": len(ref), "table_rows": rows_n, "duplicate_rows": dup,
                 "in_cli_not_in_reference": sorted(fmt(p) for p in leaves - ref),
                 "in_reference_not_in_cli": sorted(fmt(p) for p in ref - leaves),
                 "same_names": leaves == ref, "same_number": len(leaves) == len(ref)}
    res["V2"] = {"reference_count": len(V2_INFO), "role": "information only (the 1.1.0 set, older than the product)",
                 "in_cli_not_in_reference": sorted(fmt(p) for p in leaves - V2_INFO),
                 "in_reference_not_in_cli": sorted(fmt(p) for p in V2_INFO - leaves)}
    rows = []
    for p in sorted(leaves | ref):
        rows.append({"command": fmt(p), "cli_help": p in leaves, "v3_table": p in ref, "v3_row": table.get(p),
                     "options": found.get(p, {}).get("options", [])})
    res["table"] = rows
    return res


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--bin", required=True)
    ap.add_argument("--doc", required=True, help="docs/api/v3.md")
    ap.add_argument("--out")
    a = ap.parse_args()
    res = compare(a.bin, Path(a.doc))
    v3 = res["V3"]
    print(f"leaf commands of `nca --help`: {res['leaf_count']}")
    print(f"commands in the table 'Command line' of v3.md: {v3['reference_count']} ({v3['table_rows']} rows, duplicates {v3['duplicate_rows']})")
    print(f"same names: {v3['same_names']}; same number: {v3['same_number']}")
    print("in the CLI, not in the table:", v3["in_cli_not_in_reference"])
    print("in the table, not in the CLI:", v3["in_reference_not_in_cli"])
    print(f"(information) the 1.1.0 set of v2.md section 17 has {res['V2']['reference_count']}; {len(res['V2']['in_cli_not_in_reference'])} "
          f"commands of the CLI are not in it, {len(res['V2']['in_reference_not_in_cli'])} of it are not in the CLI")
    print("aliases:", res["aliases"])
    if a.out:
        Path(a.out).mkdir(parents=True, exist_ok=True)
        (Path(a.out) / "commands.json").write_text(json.dumps(res, indent=1))
    return 0 if v3["same_names"] and v3["same_number"] else 1


if __name__ == "__main__":
    sys.exit(main())
