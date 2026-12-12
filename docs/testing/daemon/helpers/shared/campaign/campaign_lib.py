#!/usr/bin/env python3
"""Shared pieces of the campaign helpers (see README.md in this folder).

Nothing here runs a test. It holds: the layout of the result index (`results.tsv`) and the atomic
append of one row, `run.json`, the git facts of a run, the environment a test process gets, and
the readers of test sources and rubric files that `by_record.py` uses.

Standard library only.
"""
from __future__ import annotations

import ast
import csv
import fcntl
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

# One row per test and attempt. `variant` is the interpreter version for the SDK rows (and empty
# otherwise): the same SDK test is run once per interpreter.
HEADER = ["suite", "file", "test", "attempt", "result", "seconds", "full", "reason", "log", "commit", "variant"]
RESULTS = ("pass", "fail", "timeout", "ignored", "skipped", "expected-failure", "unexpected-success")
FAILED = ("fail", "timeout")

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[5]  # docs/testing/daemon/helpers/shared/campaign -> repository root


def clean(text, limit: int = 400) -> str:
    """One line, no tabs: a cell of a TSV."""
    s = re.sub(r"[\t\r\n]+", " ", str(text)).strip()
    return s if len(s) <= limit else s[: limit - 3] + "..."


# ------------------------------------------------------------------ locking and the index


@contextmanager
def locked(out: Path):
    """The one lock of an out-dir: rows, run.json and plans are written under it."""
    out.mkdir(parents=True, exist_ok=True)
    fd = os.open(out / ".campaign.lock", os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def append_row(out: Path, row: dict) -> None:
    """Appends one row to results.tsv: under the lock, one O_APPEND write, fsynced."""
    missing = [h for h in HEADER if h not in row and h != "variant"]
    if missing:
        raise ValueError(f"row without {missing}")
    if row["result"] not in RESULTS:
        raise ValueError(f"unknown result {row['result']!r}")
    cells = [clean(row.get(h, "")) for h in HEADER]
    line = "\t".join(cells) + "\n"
    with locked(out):
        path = out / "results.tsv"
        fresh = not path.exists() or path.stat().st_size == 0
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
        try:
            os.write(fd, (("\t".join(HEADER) + "\n") if fresh else "").encode() + line.encode())
            os.fsync(fd)
        finally:
            os.close(fd)


def read_rows(out: Path) -> list[dict]:
    path = out / "results.tsv"
    if not path.exists():
        return []
    with open(path, newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh, delimiter="\t", quoting=csv.QUOTE_NONE))
    return rows


def key_of(row: dict) -> tuple:
    return (row["suite"], row["file"], row["test"], row.get("full", ""), row.get("variant", "") or "")


def read_tsv(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with open(path, newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh, delimiter="\t", quoting=csv.QUOTE_NONE))


def write_tsv_atomic(path: Path, header: list[str], rows: list[list]) -> None:
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write("\t".join(header) + "\n")
        for r in rows:
            fh.write("\t".join(clean(c, 2000) for c in r) + "\n")
    os.replace(tmp, path)


def update_run_json(out: Path, fn) -> dict:
    """Read-modify-write of run.json under the lock (write to a temp file, then rename)."""
    with locked(out):
        path = out / "run.json"
        data = json.loads(path.read_text()) if path.exists() else {}
        fn(data)
        tmp = path.with_name("run.json.tmp")
        tmp.write_text(json.dumps(data, indent=2, sort_keys=False) + "\n")
        os.replace(tmp, path)
        return data


# ------------------------------------------------------------------ git, machine, toolchain


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout


def head_commit(repo: Path = REPO) -> str:
    return git(repo, "rev-parse", "HEAD").strip()


def tree_dirty(repo: Path = REPO) -> list[str]:
    return [l for l in git(repo, "status", "--porcelain").splitlines() if l.strip()]


def commit_label(repo: Path = REPO) -> str:
    """The commit written in every row; `+dirty` only when the development override is on."""
    sha = head_commit(repo)
    if tree_dirty(repo):
        if os.environ.get("NCA_CAMPAIGN_ALLOW_DIRTY") != "1":
            sys.exit("campaign: the working tree is dirty; commit first (refusing to run)")
        return sha + "+dirty"
    return sha


def machine_info() -> dict:
    mem_kib = 0
    try:
        for line in open("/proc/meminfo"):
            if line.startswith("MemTotal:"):
                mem_kib = int(line.split()[1])
                break
    except OSError:
        pass
    try:
        load = open("/proc/loadavg").read().split()[:3]
    except OSError:
        load = []
    cpu_model = ""
    try:
        for line in open("/proc/cpuinfo"):
            if line.startswith("model name"):
                cpu_model = line.split(":", 1)[1].strip()
                break
    except OSError:
        pass
    return {
        "cpus": os.cpu_count(),
        "cpu_model": cpu_model,
        "memory_gib": round(mem_kib / 1024 / 1024, 1),
        "kernel": platform.release(),
        "load_average_at_start": load,
    }


def tool_version(*cmd: str) -> str:
    exe = shutil.which(cmd[0]) or str(Path.home() / ".cargo" / "bin" / cmd[0])
    try:
        return subprocess.run([exe, *cmd[1:]], capture_output=True, text=True, timeout=30).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return ""


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def free_gb(path: str) -> int:
    st = os.statvfs(path)
    return st.f_bavail * st.f_frsize // (1024**3)


# ------------------------------------------------------------------ test environment

# Knobs the tests read from the environment (found by searching daemon/tests and daemon/src). A
# stray value in the shell that starts the campaign would change what a test does, so the runner
# removes them and every NCA_* variable; NCA_FULL is set only by --full.
STRIPPED_PREFIXES = ("NCA_", "REVIEW_", "BBT_", "FT0")
STRIPPED_NAMES = ("SEEDS", "SEED_FROM", "PAR", "INVOCATION_ID", "RUST_TEST_THREADS", "RUST_TEST_NOCAPTURE")


def strip_env(env: dict) -> list[str]:
    """Removes the knob variables from `env` in place; returns the names removed."""
    gone = [k for k in env if k.startswith(STRIPPED_PREFIXES) or k in STRIPPED_NAMES]
    for k in gone:
        del env[k]
    return sorted(gone)


# ------------------------------------------------------------------ source readers

ID_RE = r"[A-Z]+-\d+"


def _unescape_rust(s: str) -> str:
    return s.replace('\\"', '"').replace("\\'", "'").replace("\\\\", "\\")


FN_RE = re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?(?:unsafe\s+)?fn\s+([A-Za-z_][A-Za-z0-9_]*)")
IGNORE_RE = re.compile(r'#\[ignore(?:\s*=\s*"((?:[^"\\]|\\.)*)")?\s*\]', re.S)


def scan_rust(path: Path) -> dict[str, dict]:
    """{fn name: {"above": the attribute and comment lines just above it, "ignore": None | reason | ""}}.

    `ignore` is None when the function has no #[ignore], the reason string when it has one, and
    "" for a bare #[ignore]. A name used twice keeps the entry that has an #[ignore], else the first.
    """
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return {}
    out: dict[str, dict] = {}
    for i, line in enumerate(lines):
        m = FN_RE.match(line)
        if not m:
            continue
        j, above = i - 1, []
        while j >= 0:
            s = lines[j].strip()
            if s.startswith(("#[", "//")):
                above.append(s)
                j -= 1
            else:
                break
        above.reverse()
        text = "\n".join(above)
        im = IGNORE_RE.search(text)
        ignore = None if not im else (_unescape_rust(im.group(1)) if im.group(1) is not None else "")
        entry = {"above": text, "ignore": ignore, "line": i + 1}
        name = m.group(1)
        if name not in out or (out[name]["ignore"] is None and ignore is not None):
            out[name] = entry
    return out


def scan_python(path: Path) -> dict[str, dict]:
    """{"Class.method" or "function": {"doc", "class_doc", "line"}} for the test methods of a file.

    `doc` is the docstring plus the comment lines just above the def and its decorators; `class_doc`
    is the same for the class.
    """
    try:
        src = path.read_text(encoding="utf-8", errors="replace")
        tree = ast.parse(src)
    except (OSError, SyntaxError):
        return {}
    lines = src.splitlines()

    def comments_above(node) -> str:
        first = min([node.lineno] + [d.lineno for d in getattr(node, "decorator_list", [])])
        j, got = first - 2, []
        while j >= 0 and lines[j].strip().startswith("#"):
            got.append(lines[j].strip())
            j -= 1
        return "\n".join(reversed(got))

    def doc_of(node) -> str:
        return (ast.get_docstring(node) or "") + "\n" + comments_above(node)

    out: dict[str, dict] = {}
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            cdoc = doc_of(node)
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name.startswith("test"):
                    out[f"{node.name}.{item.name}"] = {"doc": doc_of(item), "class_doc": cdoc, "line": item.lineno}
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test"):
            out[node.name] = {"doc": doc_of(node), "class_doc": "", "line": node.lineno}
    return out


# ------------------------------------------------------------------ rubrics and blockers


def load_rubrics(dirs: list[Path]) -> list[dict]:
    """[{"id", "name", "category", "dir"}] in file order, each directory's *.csv sorted by name."""
    records, seen = [], set()
    for d in dirs:
        for f in sorted(Path(d).glob("*.csv")):
            with open(f, newline="", encoding="utf-8") as fh:
                for row in csv.DictReader(fh):
                    rid = (row.get("id") or "").strip()
                    if rid and rid not in seen:
                        seen.add(rid)
                        records.append({"id": rid, "name": row.get("name", ""), "category": f.stem, "dir": str(d)})
    return records


def load_blockers(repo: Path = REPO) -> set[str]:
    """The ids of "Daemon blockers" and "Python SDK blockers" of docs/testing/BETA-BLOCKERS.md
    (section "1.1.0 public beta"): the lines that are only a list of ids."""
    path = repo / "docs" / "testing" / "BETA-BLOCKERS.md"
    if not path.exists():
        return set()
    md = path.read_text(encoding="utf-8")
    start = md.index("## 1.1.0 public beta")
    end = md.find("\n## ", start + 5)
    sec = md[start: end if end >= 0 else len(md)]
    d0 = sec.index("### Daemon blockers")
    s1 = sec.find("### Defects of the published 1.0.0")
    text = sec[d0: s1 if s1 >= 0 else len(sec)]
    ids: set[str] = set()
    for line in text.splitlines():
        if re.fullmatch(rf"\s*({ID_RE})(,\s*({ID_RE}))*,?\s*", line):
            ids.update(re.findall(ID_RE, line))
    return ids


# ------------------------------------------------------------------ run.json at the start of any script


def init_run(out: Path, repo: Path, command: str, cargo_version_file: str = "") -> None:
    """Creates run.json on first use and keeps its facts: commit, date, machine, toolchain, first command."""
    def upd(d: dict) -> None:
        sha = head_commit(repo)
        if d.get("commit") not in (None, sha):
            sys.exit(f"campaign: {out} holds results of commit {d['commit']}, HEAD is {sha}; use a new out-dir")
        d.setdefault("commit", sha)
        d.setdefault("created", now_iso())
        d.setdefault("machine", machine_info())
        d.setdefault("rustc", tool_version("rustc", "--version"))
        d.setdefault("python", sys.version.split()[0])
        d.setdefault("first_command", command)
        d["tree_dirty_at_last_start"] = bool(tree_dirty(repo))
        if cargo_version_file and Path(cargo_version_file).exists():
            d["cargo"] = Path(cargo_version_file).read_text().strip()
    update_run_json(out, upd)



# ------------------------------------------------------------------ secrets in logs

# The formats of the credentials the product issues (daemon/src/auth/keys.rs, auth/mod.rs,
# api/client.rs, webhooks/mod.rs), plus the usual neighbours. `secret` hits are redacted by
# import_live.sh and reported by scan_logs.sh; `info` hits are reported only (a webhook
# signature is derived from a secret but cannot be used to authenticate; the AWS key id of the
# handler tests is a throwaway of the moto harness). The CA fingerprint is not a secret and has
# no pattern here. The masked form `nca_v1.<metadata>.***` is not a hit.
SECRET_PATTERNS = [
    # (category, severity, compiled regex, cheap substring that must be in the line)
    ("api-key", "secret", re.compile(r"nca_v1\.[A-Za-z0-9_=-]{6,}\.[A-Za-z0-9_=-]{16,}"), "nca_v1."),
    ("join-token", "secret", re.compile(r"ncaj_[A-Za-z0-9_=-]{24,}"), "ncaj_"),
    ("bearer-token", "secret", re.compile(r"nca_tok_[0-9a-f]{12}_[A-Za-z0-9_-]{16,}"), "nca_tok_"),
    ("authorization-bearer", "secret",
     re.compile(r"(?i)authorization[\"']?\s*[:=]\s*[\"']?bearer\s+(?![A-Za-z0-9._~+/=-]*\.\*\*\*)[A-Za-z0-9._~+/=-]{16,}"), "earer"),
    ("api-key-in-env", "secret", re.compile(r"NCA_API_KEY=(?!\*\*\*|<|\$)[^\s\"']{16,}"), "NCA_API_KEY="),
    ("join-token-in-env", "secret", re.compile(r"NCA_JOIN_TOKEN=(?!\*\*\*|<|\$)[^\s\"']{16,}"), "NCA_JOIN_TOKEN="),
    ("pem-private-key", "secret", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"), "PRIVATE KEY"),
    ("aws-access-key-id", "info", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), "A"),
    ("webhook-signature", "info", re.compile(r"(?i)x-nca-signature[\"']?\s*[:=]\s*[\"']?t=\d+,v1=[0-9a-f]{64}"), "ignature"),
]


def find_secrets(line: str):
    """Yields (category, severity, start, end) for every credential-shaped string in a line."""
    for cat, sev, rx, hint in SECRET_PATTERNS:
        if hint in line:
            for m in rx.finditer(line):
                yield cat, sev, m.start(), m.end()


def redact_line(line: str) -> tuple[str, int]:
    """Replaces every `secret` hit by [REDACTED:<category>]; returns the new line and the count."""
    hits = sorted(((s, e, c) for c, sev, s, e in find_secrets(line) if sev == "secret"), key=lambda h: (h[0], -h[1]))
    if not hits:
        return line, 0
    out, pos, n = [], 0, 0
    for s, e, c in hits:
        if s < pos:
            continue
        out.append(line[pos:s])
        out.append(f"[REDACTED:{c}]")
        pos, n = e, n + 1
    out.append(line[pos:])
    return "".join(out), n

if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["init", "commit-label"])
    ap.add_argument("--out", default="")
    ap.add_argument("--repo", default=str(REPO))
    ap.add_argument("--command", default="")
    ap.add_argument("--cargo-version-file", default="")
    a = ap.parse_args()
    if a.cmd == "init":
        init_run(Path(a.out).resolve(), Path(a.repo).resolve(), a.command, a.cargo_version_file)
    else:
        print(commit_label(Path(a.repo).resolve()))

