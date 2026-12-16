#!/usr/bin/env python3
"""COR-025: every command of `nca --help`, recursively, compared both ways with the CLI references.

    python3 -I commands.py --bin ~/nca123/rel/nca-e7c08286 [--out DIR]

The record counts the commands of the CLI reference (the 1.1.0 set of DECISIONS.md). `DECISIONS.md` is not in the
repository, and 1.2.2 has no single CLI reference. The sources that exist are listed below and each is compared on
its own, in both directions:

  V2    docs/api/v2.md section 17, the 1.1.0 command table (the nearest thing to the 1.1.0 set in the repository).
  PUB   nabedra-docs/container-apps/reference/cli.mdx (the public CLI page; written for 1.1.0, edited in places for
        1.2.1 and 1.2.2: it has `cert` and `machine-scale`, says there is no `nca registry`, and still lists crons).
  TEXT  the commands that the 1.2.x documents name: docs/api/v3.md, docs/release-1.2*.md, README.md, plans/1.2.1 and
        plans/1.2.2 (the files that say what 1.2 added, changed or removed).

A command path is the words that lead to a command that does what it says: `app logs`, `job run cancel`.
`daemon` and `convert-state` are hidden from `--help` and are not listed by it.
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


# docs/api/v2.md section 17 (nca 1.1.0). `app deploy`, `cron *` and so on are exactly the rows of that table.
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

# nabedra-docs/container-apps/reference/cli.mdx
_PUB = """
install | init | join | status | start | stop | restart | logs | uninstall | version
app deploy | apps | app get | app status | app pods | app logs | app history | app rollback | app stop | app start | app restart | app remove
cron deploy | crons | cron get | cron pause | cron resume | cron trigger | cron runs | cron run get | cron run cancel | cron run logs | cron remove
connection deploy | connection list | connection get | connection remove | volumes | volume status
secret set | secret rotate | secret list | secret get | secret remove
cert add | cert list | cert get | cert remove
machines | machine get | machine invite | machine label | machine drain | machine remove | machine leave | machine-scale get | machine-scale remove
cluster status | cluster resources | cluster backup | cluster restore-authority | events
token create | token list | token revoke
usage | costs | prices deploy | prices get | prices remove
context add | context use | context list
"""

# What the 1.2.x documents name (v3.md, release-1.2*.md, README.md, plans/1.2.1, plans/1.2.2). Each with its source.
TEXT_SRC = {
    "install": "README.md", "init": "README.md, v3.md, release-1.2.2.md", "join": "README.md",
    "uninstall": "v3.md, release-1.2.2.md", "status": "README.md (app status), release-1.2.md", "machines": "README.md",
    "machine invite": "README.md", "machine leave": "v3.md, guarantees.md", "apps": "README.md", "app status": "README.md",
    "app pods": "README.md", "app set-max-runtime": "README.md", "deploy": "README.md, plans/1.2.2", "jobs": "README.md",
    "job trigger": "README.md", "job runs": "README.md", "volumes": "README.md", "cluster status": "README.md",
    "cluster backup": "README.md", "cluster restore-authority": "README.md", "cert add": "release-1.2.1.md, README.md",
    "cert list": "release-1.2.1.md, README.md", "cert get": "release-1.2.1.md", "cert remove": "release-1.2.1.md",
    "local-webhook create": "v3.md", "machine-scale get": "release-1.2.2.md, plans/1.2.2", "machine-scale remove": "release-1.2.2.md",
}
TEXT_GROUPS = {"webhook": "v3.md: \"`nca webhook` does not list [daemon-local webhooks]\""}
TEXT_REMOVED = {"registry": "release-1.2.2.md: `nca registry` removed (use PrivateImage)"}
TEXT_PLANNED_ABSENT = {"cert request": "plans/1.2.1/README.md names `nca cert request`"}


def parse(block: str):
    out = set()
    for line in block.strip().splitlines():
        for part in line.split("|"):
            part = part.strip()
            if part:
                out.add(words(part))
    return out


V2_SET, PUB_SET = parse(_V2), parse(_PUB)
TEXT_SET = {words(k) for k in TEXT_SRC}


# ---------------------------------------------------------------- recursive --help


def run_help(binary: str, path: tuple) -> str:
    r = subprocess.run([binary, *path, "--help"], capture_output=True, text=True, timeout=30)
    if r.returncode != 0:
        raise SystemExit(f"{binary} {' '.join(path)} --help exited {r.returncode}: {r.stderr[:200]}")
    return r.stdout


def parse_help(text: str):
    """(subcommands as [(name, description)], options as [flag names], aliases)."""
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


def compare(binary: str):
    found, aliases = enumerate_cli(binary)
    leaves = {p for p, v in found.items() if v["leaf"]}
    groups = {p for p, v in found.items() if not v["leaf"]}
    res = {"binary": binary, "leaf_count": len(leaves), "leaves": sorted(fmt(p) for p in leaves),
           "groups_without_command_of_their_own": sorted(fmt(p) for p in groups), "aliases": {fmt(k): v for k, v in aliases.items()}}
    for name, ref in (("V2", V2_SET), ("PUB", PUB_SET)):
        # a reference may name a group's command through the group itself (`webhook`), compare leaves only
        res[name] = {
            "reference_count": len(ref),
            "in_cli_not_in_reference": sorted(fmt(p) for p in leaves - ref),
            "in_reference_not_in_cli": sorted(fmt(p) for p in ref - leaves),
        }
    text_in = {p for p in TEXT_SET}
    res["TEXT"] = {
        "named_count": len(text_in),
        "named_but_absent_from_cli": sorted(fmt(p) for p in text_in - leaves),
        "in_cli_not_named_by_1_2_text": sorted(fmt(p) for p in leaves - text_in),
        "groups_named": TEXT_GROUPS, "removed_named": TEXT_REMOVED, "planned_but_absent": {
            k: {"source": v, "in_cli": words(k) in leaves} for k, v in TEXT_PLANNED_ABSENT.items()},
    }
    # the three-way table
    rows = []
    for p in sorted(leaves | V2_SET | PUB_SET | text_in):
        rows.append({"command": fmt(p), "cli_1_2_2": p in leaves, "v2_s17_1_1_0": p in V2_SET, "public_cli_mdx": p in PUB_SET,
                     "named_by_1_2_text": p in text_in, "options": found.get(p, {}).get("options", [])})
    res["table"] = rows
    return res


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--bin", required=True)
    ap.add_argument("--out")
    a = ap.parse_args()
    res = compare(a.bin)
    print(f"leaf commands of `nca --help`: {res['leaf_count']}")
    print(f"1.1.0 set (v2.md section 17): {res['V2']['reference_count']} commands (counting the hidden `daemon`)")
    print(f"public cli.mdx: {res['PUB']['reference_count']} commands; 1.2.x text names {res['TEXT']['named_count']}")
    for name in ("V2", "PUB"):
        print(f"\n{name}: in the CLI, not in the reference ({len(res[name]['in_cli_not_in_reference'])}):")
        print("  " + ", ".join(res[name]["in_cli_not_in_reference"]))
        print(f"{name}: in the reference, not in the CLI ({len(res[name]['in_reference_not_in_cli'])}):")
        print("  " + ", ".join(res[name]["in_reference_not_in_cli"]))
    print("\nTEXT: named by the 1.2.x documents but absent from the CLI:", res["TEXT"]["named_but_absent_from_cli"])
    print("TEXT: in the CLI but not named by any 1.2.x document:", ", ".join(res["TEXT"]["in_cli_not_named_by_1_2_text"]))
    print("aliases:", res["aliases"])
    if a.out:
        Path(a.out).mkdir(parents=True, exist_ok=True)
        (Path(a.out) / "commands.json").write_text(json.dumps(res, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
