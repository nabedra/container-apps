#!/usr/bin/env python3
"""Audit code and performance review coverage against the rubric CSVs."""

import argparse
from collections import Counter
import csv
from dataclasses import dataclass
from pathlib import Path
import re
import sys


ROOT = Path(__file__).resolve().parents[2]
PROJECTS = ("daemon", "sdk/python")
CSV_FIELDS = ("id", "type", "functionality", "name", "specification", "pass_criteria")
REVIEW_HEADING = "## Code and performance review"
REVIEW_FIELDS = ("Verdict", "Source", "Verification", "Performance", "Outstanding")
KINDS = ("use-case", "invariant", "liveness")
VERDICTS = {"PASS": "🟢 PASS", "FAIL": "🔴 FAIL", "UNVERIFIED": "🟠 UNVERIFIED"}
CATEGORY_NAMES = {"edge_cases": "Edge cases", "fault_tolerance": "Fault tolerance",
                  "resource_management": "Resource management"}


@dataclass(frozen=True)
class Guarantee:
    id: str
    kind: str
    functionality: str
    name: str
    category: str
    verdict: str
    evidence: str
    reviewed: bool


def read_evidence(path):
    if not path.exists():
        return "UNVERIFIED", "none", False

    relative = path.relative_to(path.parents[2]).as_posix()
    text = path.read_text(encoding="utf-8")
    historical_pass = (
        "## PR1 implementation review\n\n**Full rubric status** PASS" in text
    )
    _, heading, review = text.partition(f"\n{REVIEW_HEADING}\n")
    if not heading:
        if historical_pass:
            return "PASS", f"[PR1 evidence]({relative}#pr1-implementation-review)", True
        return "UNVERIFIED", f"[Historical design evidence]({relative})", False

    section = review.split("\n## ", maxsplit=1)[0]
    fields = {}
    for field in REVIEW_FIELDS:
        matches = re.findall(rf"^- {field}: (\S[^\n]*)$", section, flags=re.MULTILINE)
        if len(matches) != 1:
            raise ValueError(f"{path}: review section requires one nonempty '{field}' field")
        fields[field] = matches[0]
    verdict = fields["Verdict"]
    if verdict not in VERDICTS:
        raise ValueError(f"{path}: unknown verdict {verdict!r}")
    if (verdict == "PASS") != (fields["Outstanding"] == "none"):
        raise ValueError(f"{path}: only PASS may have no outstanding criteria")
    results = f"{fields['Verification']} {fields['Performance']}"
    if verdict == "PASS" and not re.search(r"\[[^]]+\]\([^)]+\)", results):
        raise ValueError(f"{path}: PASS requires a link to verification evidence")
    anchor = "#code-and-performance-review"
    return verdict, f"[Code and performance review]({relative}{anchor})", True


def read_project(project):
    guarantees = []
    seen = set()
    for rubric in sorted((project / "rubrics").glob("*.csv")):
        category = rubric.stem
        with rubric.open(encoding="utf-8-sig", newline="") as stream:
            reader = csv.DictReader(stream)
            if tuple(reader.fieldnames or ()) != CSV_FIELDS:
                raise ValueError(f"{rubric}: expected the six rubric columns")
            for record in reader:
                if None in record or any(not value or not value.strip() for value in record.values()):
                    raise ValueError(f"{rubric}:{reader.line_num}: malformed rubric record")
                ident = record["id"]
                if not re.fullmatch(r"[A-Z]+-\d{3}", ident) or ident in seen:
                    raise ValueError(f"{rubric}:{reader.line_num}: invalid or duplicate ID {ident}")
                if record["type"] not in KINDS:
                    raise ValueError(f"{rubric}:{reader.line_num}: invalid kind {record['type']}")
                seen.add(ident)
                evidence = project / "evidence" / category / f"{ident}.md"
                verdict, link, reviewed = read_evidence(evidence)
                guarantees.append(Guarantee(ident, record["type"], record["functionality"],
                                            record["name"], category, verdict, link, reviewed))

    if not guarantees:
        raise ValueError(f"{project}: no rubric records")
    paths = {f"{g.category}/{g.id}.md" for g in guarantees}
    for evidence in (project / "evidence").glob("*/*.md"):
        if re.fullmatch(r"[A-Z]+-\d{3}", evidence.stem):
            relative = evidence.relative_to(project / "evidence").as_posix()
            if relative not in paths:
                raise ValueError(f"{evidence}: no matching rubric record")
    return guarantees


def row(*cells):
    return "| " + " | ".join(str(cell).replace("|", r"\|") for cell in cells) + " |"


def numbers(guarantees):
    counts = Counter(guarantee.verdict for guarantee in guarantees)
    return (len(guarantees), *(counts[verdict] for verdict in VERDICTS))


def grouped(guarantees, attribute):
    groups = {}
    for guarantee in guarantees:
        groups.setdefault(getattr(guarantee, attribute), []).append(guarantee)
    return groups


def category_name(value):
    return CATEGORY_NAMES.get(value, value.capitalize())


def render_status(title, guarantees, commit, branch):
    totals = numbers(guarantees)
    categories = grouped(guarantees, "category")
    functionality = grouped(guarantees, "functionality")
    kinds = Counter(guarantee.kind for guarantee in guarantees)
    reviewed = sum(guarantee.reviewed for guarantee in guarantees)
    all_pass = totals[0] == totals[1]
    verdict = "ACCEPTED" if all_pass else "NOT ACCEPTED"
    yield f"{title}\n"
    yield row("Metadata", "Value")
    yield row("---", "---")
    yield row("Repository", "nabedra/container-apps")
    yield row("Commit", commit)
    yield row("Branch", branch)
    yield row("Review", "Code and performance")
    yield row("Verdict", verdict)
    yield "\n## 1. Summary\n"
    yield row("Guarantees", *VERDICTS.values())
    yield row(*("---:" for _ in totals))
    yield row(*totals)
    yield ""
    yield f"Evidence reviewed for {reviewed} of {totals[0]} guarantees."
    yield "By type: " + ", ".join(f"{kinds[kind]} {kind}" for kind in KINDS) + "."

    for index, field, groups in ((2, "Functional", functionality), (3, "Rubric", categories)):
        yield f"\n## {index}. {field} coverage\n"
        yield row("Functionality" if index == 2 else "Rubric", "Total", "Pass", "Fail", "Unverified")
        yield row("---", "---:", "---:", "---:", "---:")
        for value, guarantees_in_group in groups.items():
            label = value if index == 2 else f"[{category_name(value)}](rubrics/{value}.csv)"
            yield row(label, *numbers(guarantees_in_group))
        yield row("**Total**", *(f"**{total}**" for total in totals))

    yield "\n## 4. Guarantee status\n"
    yield ("Historical design evidence remains linked where implementation evidence is pending. "
           "Evidence for a guarantee is stored under its rubric category.")
    for value, guarantees_in_group in categories.items():
        yield f"\n### {category_name(value)}\n"
        yield row("ID", "Type", "Functionality", "Name", "Status", "Evidence")
        yield row("---", "---", "---", "---", "---", "---")
        for guarantee in guarantees_in_group:
            yield row(guarantee.id, guarantee.kind, guarantee.functionality, guarantee.name,
                      VERDICTS[guarantee.verdict], guarantee.evidence)

    yield "\n## 5. Failed guarantees\n"
    failed = [guarantee for guarantee in guarantees if guarantee.verdict == "FAIL"]
    for guarantee in failed:
        yield f"- {guarantee.id} {guarantee.name}. {guarantee.evidence}"
    if not failed:
        yield "No observed failures are recorded."

    yield "\n## 6. Unverified guarantees\n"
    yield (f"{totals[3]} guarantees remain unverified. Each reviewed guarantee's evidence file "
           "lists its outstanding criteria.")

    yield "\n## 7. Acceptance\n"
    yield row("Requirement", "Satisfied")
    yield row("---", "---")
    yield row("Every rubric record has been reviewed", "YES" if reviewed == totals[0] else "NO")
    yield row("Every guarantee has passed", "YES" if all_pass else "NO")
    yield f"\n**Final verdict:** {verdict}"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", choices=PROJECTS, action="append")
    parser.add_argument("--require-complete", action="store_true",
                        help="fail if any record lacks code and performance review coverage")
    parser.add_argument("--write-status", metavar="COMMIT",
                        help="regenerate STATUS.md with this reviewed commit in its metadata")
    parser.add_argument("--branch", default="review/system-code-performance")
    args = parser.parse_args()
    all_reviewed = True
    try:
        for name in args.project or PROJECTS:
            project = ROOT / "docs" / "testing" / name
            guarantees = read_project(project)
            missing = [guarantee.id for guarantee in guarantees if not guarantee.reviewed]
            total, passed, failed, unverified = numbers(guarantees)
            print(f"{name}: {total-len(missing)}/{total} reviewed, "
                  f"{passed} pass, {failed} fail, {unverified} unverified")
            if missing:
                all_reviewed = False
                if args.require_complete:
                    print(f"{name}: missing implementation review: {', '.join(missing)}")
            if args.write_status:
                path = project / "STATUS.md"
                title = path.read_text(encoding="utf-8").splitlines()[0]
                lines = render_status(title, guarantees, args.write_status, args.branch)
                path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    except (OSError, ValueError) as error:
        print(error, file=sys.stderr)
        return 2
    return int(args.require_complete and not all_reviewed)


if __name__ == "__main__":
    sys.exit(main())
