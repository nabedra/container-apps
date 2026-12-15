#!/usr/bin/env python3
"""PYCOR-023, step 1: list every capitalised identifier the documents show as code, with file and line.

This runs before anything is compared with `__all__` (and imports nothing from the SDK). Sources:
  * the 1.2 documents: plans/1.2.0/*.md, plans/1.2.1/*.md, plans/1.2.2/*.md, docs/release-1.2*.md, sdk/python/README.md
  * the 1.1.0 plan (plans/1.1.0/**), because plans/1.2.0 has no result-type blocks of its own: it keeps
    those of the 1.1.0 plan unless it says otherwise. The table marks the file of each name.
A token is a candidate when it stands inside an inline code span, or inside a fenced block that is Python or has no
language (Rust, SQL, JSON and console blocks are skipped). One row per token: all its places, first place first.

Usage: python3 extract_names.py REPO_ROOT OUT_TSV
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

DOCS_12 = [
    "plans/1.2.0/README.md", "plans/1.2.0/cluster.md", "plans/1.2.0/jobs.md",
    "plans/1.2.0/networking-and-storage.md", "plans/1.2.0/implementation.md",
    "plans/1.2.1/README.md", "plans/1.2.1/implementation.md",
    "plans/1.2.2/README.md", "plans/1.2.2/implementation.md",
    "docs/release-1.2.md", "docs/release-1.2.1.md", "docs/release-1.2.2.md",
    "sdk/python/README.md",
]
TOKEN = re.compile(r"(?<![\w.])[A-Z][A-Za-z0-9]+\b")
SPAN = re.compile(r"`([^`]+)`")
CODE_LANGS = {"python", "py", ""}


def scan(repo: Path, rel: str, out: dict[str, list[tuple[str, int, str, str]]], base: str) -> None:
    lang: str | None = None
    for number, line in enumerate((repo / rel).read_text(encoding="utf-8").splitlines(), 1):
        if line.startswith("```"):
            lang = None if lang is not None else line[3:].strip()
            continue
        if lang is not None:
            spans, context = ([line] if lang in CODE_LANGS else []), "block"
        else:
            spans, context = SPAN.findall(line), "span"
        for span in spans:
            for token in TOKEN.findall(span):
                out.setdefault(token, []).append((rel, number, base, context))


def main() -> int:
    repo, out_path = Path(sys.argv[1]), Path(sys.argv[2])
    found: dict[str, list[tuple[str, int, str, str]]] = {}
    for rel in DOCS_12:
        scan(repo, rel, found, "1.2")
    for path in sorted((repo / "plans/1.1.0").rglob("*.md")):
        scan(repo, path.relative_to(repo).as_posix(), found, "1.1")
    with out_path.open("w", encoding="utf-8") as handle:
        handle.write("name\tfirst_place\tplaces_1_2\tplaces_1_1\tin_code_block\tplaces\n")
        for name in sorted(found):
            places = found[name]
            twelve = [p for p in places if p[2] == "1.2"]
            ordered = twelve + [p for p in places if p[2] == "1.1"]
            shown: list[str] = []
            for rel, number, _, context in ordered:
                label = f"{rel}:{number}{'[block]' if context == 'block' else ''}"
                if label not in shown:
                    shown.append(label)
            in_block = "block" if any(p[3] == "block" for p in ordered) else "span"
            handle.write(f"{name}\t{ordered[0][0]}:{ordered[0][1]}\t{len(twelve)}\t{len(places) - len(twelve)}\t{in_block}\t"
                         f"{' '.join(shown[:8])}{' ...' if len(shown) > 8 else ''}\n")
    print(f"{len(found)} candidate tokens written to {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
