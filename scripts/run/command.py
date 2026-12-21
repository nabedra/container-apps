#!/usr/bin/env python3
"""Write the command that runs one record's check, for .github/workflows/record.yml.

Usage: command.py PRODUCT_ROOT RECORD_ID OUT_FILE

With RECORD_COMMAND set and not empty, that text is the command. Otherwise it is derived from the
record's note, docs/testing/1.2.2-backlog/evidence/<ID>.md of the product checkout: the indented code
block of its last "Rerun" section, product run only. The derivation:

- stops at the first line that names the mutant control (`mutant`, `mut-`, `--control`, `OUT-mut`);
- drops comment lines and trailing `# ...` comments;
- drops `NCA_BIN=...` assignments, so the binary built by the workflow (`~/nca123/rel/CURRENT`) is used;
- replaces the output placeholder `OUT_DIR`, `OUTDIR` or `OUT` with "$RECORD_OUT".

A note whose rerun command is inline text rather than an indented block is not derived: pass the command.
The command runs with `bash -e` from the root of the product checkout.
"""
import os
import re
import sys

ID = re.compile(r"^[A-Z][A-Z0-9]*-[0-9]+$")
CONTROL = re.compile(r"mutant|\bmut-|--control|OUT-mut")
PLACEHOLDER = re.compile(r"(?<![\w$/{.-])(OUT_DIR|OUTDIR|OUT)(?![\w/.-])")
PINNED_BINARY = re.compile(r"\s*\bNCA_BIN=\S+")
COMMENT = re.compile(r"\s+#\s.*$")


def fail(text):
    print(f"::error::{text}")
    sys.exit(1)


def derive(note):
    lines = note.splitlines()
    starts = [i for i, line in enumerate(lines) if re.match(r"^(#+\s*)?Rerun\b", line)]
    if not starts:
        return None, "the note has no Rerun section"
    commands = []
    for line in lines[starts[-1] + 1:]:
        if line.startswith("#"):
            break
        if not line.strip():
            continue
        if not line.startswith(("    ", "\t")):
            if commands:
                break
            continue
        text = line.strip()
        if CONTROL.search(text):
            break
        if text.startswith("#"):
            continue
        text = COMMENT.sub("", text)
        text = PINNED_BINARY.sub("", text).rstrip()
        if text in ("", "export"):
            continue
        commands.append(PLACEHOLDER.sub('"$RECORD_OUT"', text))
    if not commands:
        return None, "the Rerun section has no indented command block"
    return commands, None


def main():
    product, record, out_file = sys.argv[1:4]
    if not ID.match(record):
        fail(f"record must look like COR-072, got {record!r}")
    given = os.environ.get("RECORD_COMMAND", "").strip()
    note_path = os.path.join("docs", "testing", "1.2.2-backlog", "evidence", f"{record}.md")
    if given:
        source = "the command input"
        commands = [given]
    else:
        full = os.path.join(product, note_path)
        if not os.path.isfile(full):
            fail(f"{note_path} is not in the checkout; pass the command input")
        with open(full, encoding="utf-8") as f:
            commands, why = derive(f.read())
        if commands is None:
            fail(f"cannot derive the command from {note_path}: {why}; pass the command input")
        source = note_path
    with open(out_file, "w", encoding="utf-8") as f:
        f.write(f"# {record}, from {source}\n")
        f.write("\n".join(commands) + "\n")
    print(f"Command for {record}, from {source}:")
    for line in commands:
        print(f"  {line}")


if __name__ == "__main__":
    main()
