#!/usr/bin/env python3
"""Print how work flowed through the repository since the last harness review, as Markdown.

Reads the GitHub REST API through `gh` and local Git. Writes nothing and starts no run. Run
`git fetch origin` first.

Work here lands by PR into release and backlog branches, and a PR merges seconds after it
opens. So this counts PRs on every base branch, and it does not report opened-to-merged as a wait.

  collect.py                      from the last `Until:` in log.md, or the last 7 days
  collect.py --since 2026-12-05   from an ISO date or time

Python standard library only.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import statistics
import subprocess
import sys
from collections import Counter, defaultdict
from pathlib import Path

SKILL = Path(__file__).resolve().parents[1]
HARNESS = ("AGENTS.md", "CLAUDE.md", ".agents")
REPAIR = re.compile(r"\b(fix(es|ed|up)?|revert|flak\w*|follow-?ups?|repair|regression|retry|re-?test|rerun|second)\b", re.I)
RECORD = re.compile(r"\b[A-Z]{2,6}-\d{3}\b")
UTC = dt.timezone.utc


def run(*args: str) -> str:
    done = subprocess.run(args, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if done.returncode:
        sys.exit(f"{' '.join(args[:4])} failed: {done.stderr.strip()}")
    return done.stdout


def git(*args: str) -> str:
    return run("git", *args).strip()


def when(text: str) -> dt.datetime:
    moment = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def spread(values: list[float], unit: str, scale: float) -> str:
    if not values:
        return "no data"
    ordered = sorted(v / scale for v in values)
    p90 = ordered[min(len(ordered) - 1, int(len(ordered) * 0.9))]
    return f"median {statistics.median(ordered):.1f} {unit}, p90 {p90:.1f} {unit}, n={len(ordered)}"


def table(header: list[str], rows: list[list]) -> None:
    print("\n| " + " | ".join(header) + " |\n|" + " --- |" * len(header))
    for row in rows:
        print("| " + " | ".join(str(cell).replace("|", "/") for cell in row) + " |")
    print()


def start_of(since: str | None) -> dt.datetime:
    if not since:
        log = SKILL / "log.md"
        found = re.findall(r"^Until: (\S+)", log.read_text("utf-8"), re.M) if log.exists() else []
        since = found[0] if found else (dt.datetime.now(UTC) - dt.timedelta(days=7)).isoformat()
    return when(since)


def pulls(repo: str, start: dt.datetime) -> list[dict]:
    found, page = [], 1
    while True:
        batch = json.loads(run("gh", "api", f"repos/{repo}/pulls?state=all&sort=created&direction=desc&per_page=100&page={page}"))
        found += [p for p in batch if when(p["created_at"]) >= start]
        if len(batch) < 100 or when(batch[-1]["created_at"]) < start:
            return found
        page += 1


def report_work(prs: list[dict], start: dt.datetime, now: dt.datetime) -> None:
    days = max((now - start).total_seconds() / 86400, 0.1)
    merged = [p for p in prs if p["merged_at"]]
    print(f"## Landed\n\n{len(merged)} PRs merged in {days:.1f} days ({len(merged) / days:.1f} a day), "
          f"{len(prs) - len(merged)} not merged.")
    wait = [(when(p["merged_at"]) - when(p["created_at"])).total_seconds() for p in merged]
    print(f"\n- Opened to merged: {spread(wait, 's', 1)}. Over an hour: {sum(w > 3600 for w in wait)}.")
    fixes = [p for p in merged if p["head"]["ref"].startswith("fix/") or REPAIR.search(p["title"])]
    print(f"- Read as repair (a `fix/` branch, or fix, revert, re-test, second in the title): {len(fixes)} of {len(merged)}.")

    by_day: dict[str, Counter] = defaultdict(Counter)
    for p in merged:
        by_day[p["merged_at"][:10]]["merged"] += 1
        by_day[p["merged_at"][:10]]["repair"] += p in fixes
    table(["Day", "Merged", "Repair"], [[d, c["merged"], c["repair"]] for d, c in sorted(by_day.items())])
    base = Counter(p["base"]["ref"] for p in merged)
    table(["Base branch", "Merged PRs"], base.most_common())

    named: dict[str, list[int]] = defaultdict(list)
    for p in merged:
        for record in set(RECORD.findall(p["title"] + " " + p["head"]["ref"].upper())):
            named[record].append(p["number"])
    again = sorted(((r, n) for r, n in named.items() if len(n) > 1), key=lambda rn: -len(rn[1]))
    print(f"Records named by more than one PR: {len(again)} of {len(named)}; by more than two: {sum(len(n) > 2 for _, n in again)}.")
    if again:
        table(["Record", "PRs"], [[r, " ".join(f"#{n}" for n in sorted(ns))] for r, ns in again[:15]])

    waiting = [p for p in prs if p["state"] == "open"]
    closed = [p for p in prs if p["state"] == "closed" and not p["merged_at"]]
    print(f"Open: {len(waiting)}. Closed without a merge: {len(closed)}.")
    if waiting or closed:
        table(["PR", "State", "Age (days)", "Title"],
              [[f"#{p['number']}", "draft" if p["draft"] else p["state"],
                f"{(now - when(p['created_at'])).total_seconds() / 86400:.1f}", p["title"][:80]] for p in waiting + closed])


def report_ci(repo: str, start: dt.datetime) -> None:
    listing = run("gh", "api", "--paginate", f"repos/{repo}/actions/runs?created=>={start:%Y-%m-%dT%H:%M:%SZ}&per_page=100",
                  "--jq", ".workflow_runs[] | {name, event, status, conclusion, created_at, run_started_at, updated_at, head_branch, run_attempt}")
    runs = [json.loads(line) for line in listing.splitlines() if line]
    print(f"## CI\n\n{len(runs)} runs created in the window.")
    if not runs:
        return
    print("\n- By event: " + ", ".join(f"{k} {n}" for k, n in Counter(r["event"] for r in runs).most_common()))
    print("- By result: " + ", ".join(f"{k} {n}" for k, n in Counter(r["conclusion"] or r["status"] for r in runs).most_common()))
    print(f"- Rerun at least once: {sum(r['run_attempt'] > 1 for r in runs)}")
    rows, limit = [], []
    by_name: dict[str, list[dict]] = defaultdict(list)
    for r in runs:
        r["secs"] = (when(r["updated_at"]) - when(r["run_started_at"])).total_seconds()
        by_name[r["name"]].append(r)
        if r["conclusion"] == "cancelled" and r["secs"] >= 115 * 60:
            limit.append(r)
    for name, group in sorted(by_name.items(), key=lambda kv: -sum(r["secs"] for r in kv[1])):
        results = Counter(r["conclusion"] or r["status"] for r in group)
        rows.append([name, len(group), ", ".join(f"{k} {n}" for k, n in results.most_common()),
                     f"{sum(r['secs'] for r in group) / 3600:.1f}", spread([r["secs"] for r in group], "min", 60)])
    table(["Workflow", "Runs", "Results", "Hours", "Duration of a run"], rows)
    print(f"Cancelled at about two hours (a job reached its limit): {len(limit)}"
          + (": " + ", ".join(f"{r['head_branch']} {r['created_at'][:10]}" for r in limit) if limit else "") + ".")
    print("A run's duration is its last update minus its start, so it includes queueing between jobs.")


def report_harness(start: dt.datetime, head: str) -> None:
    def sizes(rev: str) -> dict[str, int]:
        out = {}
        for line in git("ls-tree", "-r", "-l", rev, *HARNESS).splitlines():
            meta, path = line.split("\t", 1)
            if path.endswith(".md"):
                out[path] = int(meta.split()[3])
        return out

    base = git("rev-list", "--first-parent", "-1", f"--before={start.isoformat()}", head)
    before, after = (sizes(base) if base else {}), sizes(head)
    print(f"\n## Harness\n\nRule and skill text on `main`: {sum(before.values())} bytes before, {sum(after.values())} now.")
    rows = [[f"`{p}`", before.get(p, 0), after.get(p, 0)] for p in sorted(before.keys() | after.keys()) if before.get(p) != after.get(p)]
    if rows:
        table(["Changed file", "Before", "Now"], rows)
    count = size = 0
    for line in git("ls-tree", "-r", "-l", head, "docs/testing").splitlines():
        count, size = count + 1, size + int(line.split()[3])
    print(f"`docs/testing` on `main`: {count} files, {size / 1e6:.1f} MB.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--since", help="ISO date or time; default: the last review's `Until:`, or 7 days")
    parser.add_argument("--head", default="origin/main")
    args = parser.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")

    start, now = start_of(args.since), dt.datetime.now(UTC)
    head = git("rev-parse", args.head + "^{commit}")
    repo = json.loads(run("gh", "api", "repos/{owner}/{repo}"))["full_name"]
    print(f"# Work since the last harness review\n\nFrom {start:%Y-%m-%dT%H:%M:%SZ} until {now:%Y-%m-%dT%H:%M:%SZ}. Head: `{head}`\n")
    report_work(pulls(repo, start), start, now)
    report_ci(repo, start)
    report_harness(start, head)


if __name__ == "__main__":
    main()
