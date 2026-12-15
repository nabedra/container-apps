#!/usr/bin/env python3
"""PYCMP-007: the typed package passes a strict type check, measured on the installed wheel.

Steps: copy sdk/python to a temporary directory, build the wheel and the sdist there, install the wheel in a fresh
virtual environment, and check that installation (never the source tree) with mypy --strict and strict pyright.
The expected types come from the record (the table EXPECTED below), not from the SDK code.

Usage: python3 check.py [--out DIR] [--tools DIR]      exit 0 only when every criterion is observed true
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[4]
DEFAULT_TOOLS = Path.home() / "nca123" / "venv" / "bin"

# What the record demands of `reveal_type` (module qualifiers are stripped before comparing).
EXPECTED = {
    "R01": "Cluster", "R02": "Cluster", "R03": "Deployment", "R04": "Preview", "R05": "Deployment",
    "R06": "list[App]", "R07": "App", "R08": "Watch", "R09": "Event", "R10": "JobRun",
    "R11": "list[CostRow]", "R12": "Decimal", "R13": "Decimal", "R14": "Decimal", "R15": "Decimal",
    "R16": "Token", "R17": "JobRun", "R18": "AppStatus", "R19": "MachineScaleStatus", "R20": "Certificate",
    "R21": "SecretInfo", "R22": "LogStream", "R23": "DeploymentStatus", "R24": "list[Machine]", "R25": "Event",
}
MISTAKES = [f"M{i:02d}" for i in range(1, 11)]

LOG: list[str] = []


def say(line: str = "") -> None:
    print(line, flush=True)
    LOG.append(line)


def run(cmd: list[str], cwd: Path | None = None, env: dict[str, str] | None = None) -> tuple[int, str]:
    proc = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True)
    return proc.returncode, proc.stdout + proc.stderr


def norm(type_text: str) -> str:
    return re.sub(r"\b(?:[A-Za-z_]\w*\.)+(?=[A-Za-z_])", "", type_text)


def markers(path: Path) -> dict[int, str]:
    found: dict[int, str] = {}
    for number, line in enumerate(path.read_text().splitlines(), 1):
        match = re.search(r"#\s*([RM]\d\d)\s*$", line)
        if match:
            found[number] = match.group(1)
    return found


def tree_sha256(src: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(src.rglob("*.py")):
        digest.update(path.relative_to(src).as_posix().encode() + b"\0" + path.read_bytes() + b"\0")
    return digest.hexdigest()


class Result:
    """Diagnostics of one checker run: errors and warnings as (line, text, code), reveals as line -> type."""

    def __init__(self, errors: list[tuple[str, int, str, str]], reveals: dict[int, str], summary: str,
                 warnings: int = 0) -> None:
        self.errors = errors  # (file, line, message, code)
        self.reveals = reveals
        self.summary = summary
        self.warnings = warnings


def mypy(tools: Path, python: Path, cwd: Path, cache: Path, target: list[str]) -> tuple[Result, str]:
    code, out = run([str(tools / "mypy"), "--strict", "--show-error-codes", "--no-color-output", "--no-pretty",
                     "--python-executable", str(python), "--cache-dir", str(cache), *target], cwd=cwd)
    errors: list[tuple[str, int, str, str]] = []
    reveals: dict[int, str] = {}
    summary = ""
    for line in out.splitlines():
        match = re.match(r"^(.*?):(\d+): (error|note): (.*)$", line)
        if match:
            file, number, kind, text = match.group(1), int(match.group(2)), match.group(3), match.group(4)
            if kind == "error":
                tag = re.search(r"\s\[([\w-]+)\]$", text)
                errors.append((file, number, text[:tag.start()] if tag else text, tag.group(1) if tag else ""))
            else:
                shown = re.match(r'Revealed type is "(.*)"$', text)
                if shown:
                    reveals[number] = shown.group(1)
        elif line.startswith(("Success", "Found")):
            summary = line
    return Result(errors, reveals, summary), out


def pyright(tools: Path, python: Path, cwd: Path, target: list[str]) -> tuple[Result, str]:
    (cwd / "pyrightconfig.json").write_text(json.dumps({"typeCheckingMode": "strict"}))
    code, out = run([str(tools / "pyright"), "--outputjson", "--pythonpath", str(python), *target], cwd=cwd)
    start = out.find("{")
    data = json.loads(out[start:])
    errors: list[tuple[str, int, str, str]] = []
    reveals: dict[int, str] = {}
    warnings = 0
    for item in data["generalDiagnostics"]:
        line = item["range"]["start"]["line"] + 1
        if item["severity"] == "error":
            errors.append((item["file"], line, item["message"].replace("\n", " "), item.get("rule", "")))
        elif item["severity"] == "warning":
            warnings += 1
        elif item["severity"] == "information":
            shown = re.match(r'Type of "(?:.*)" is "(.*)"$', item["message"], re.S)
            if shown:
                reveals[line] = shown.group(1)
    s = data["summary"]
    summary = f'{s["errorCount"]} errors, {s["warningCount"]} warnings, {s["informationCount"]} informations'
    return Result(errors, reveals, summary, warnings), out


def show_errors(label: str, result: Result, base: str) -> None:
    say(f"{label}: {result.summary or '(no summary line)'}")
    for file, line, text, code in result.errors:
        say(f"  {file.replace(base, '<venv>')}:{line}: {text[:230]} [{code}]")


def inventory(python: Path) -> dict[str, object]:
    """Public surface of the installed package, used only to confirm the client leaves nothing out."""
    script = r"""
import inspect, json, typing
import nabedra_container_apps as n
def pub(cls):
    return sorted(m for m, v in inspect.getmembers(cls) if not m.startswith('_') and callable(v)
                  and not isinstance(inspect.getattr_static(cls, m), property))
collections = {}
for name, ann in n.Cluster.__annotations__.items():
    cls = getattr(n, ann, None)
    if cls is not None and ann.endswith('Collection'):
        collections[name] = pub(cls)
collections['jobs.runs'] = pub(n.JobRunCollection)
classes = [c for c in map(lambda k: getattr(n, k), n.__all__) if inspect.isclass(c) and c.__module__.endswith(('specs', 'aws'))]
classes.append(n.aws.IAM)
print(json.dumps({'collections': collections, 'cluster': pub(n.Cluster), 'deployment': pub(n.Deployment),
                  'watch': pub(n.Watch), 'event': pub(n.Event), 'logstream': pub(__import__('nabedra_container_apps._common', fromlist=['LogStream']).LogStream),
                  'constructors': sorted({c.__name__ for c in classes}), 'functions': ['verify', 'infra']}))
"""
    code, out = run([str(python), "-c", script])
    if code != 0:
        raise SystemExit(f"inventory failed: {out}")
    return json.loads(out)


def coverage(client: Path, surface: dict[str, object]) -> list[str]:
    """Names of public calls that client.py does not make (matched by dotted call path)."""
    calls: set[str] = set()
    names: set[str] = set()
    for node in ast.walk(ast.parse(client.read_text())):
        if isinstance(node, ast.Call):
            calls.add(ast.unparse(node.func))
            if isinstance(node.func, ast.Name):
                names.add(node.func.id)
    missing: list[str] = []

    def called(suffix: str) -> bool:
        return any(c == suffix or c.endswith("." + suffix) for c in calls)

    collections: dict[str, list[str]] = surface["collections"]  # type: ignore[assignment]
    for path, methods in collections.items():
        for method in methods:
            if not called(f"{path}.{method}"):
                missing.append(f"cluster.{path}.{method}")
    for method in surface["cluster"]:  # type: ignore[attr-defined]
        if not called(method) and not called(f"Cluster.{method}"):
            missing.append(f"Cluster.{method}")
    for key in ("deployment", "watch", "logstream"):
        for method in surface[key]:  # type: ignore[attr-defined]
            if not called(method):
                missing.append(f"{key}.{method}")
    for method in surface["event"]:  # type: ignore[attr-defined]
        if not called(f"Event.{method}"):
            missing.append(f"Event.{method}")
    for name in surface["constructors"]:  # type: ignore[attr-defined]
        if name not in names and not called(f"aws.{name}"):
            missing.append(f"{name}(...)")
    for name in ("webhook.verify", "aws.infra"):
        if not called(name):
            missing.append(name)
    return missing


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path, default=REPO / "docs/testing/1.2.2-backlog/evidence/assets/PYCMP-007")
    parser.add_argument("--tools", type=Path, default=DEFAULT_TOOLS)
    args = parser.parse_args()
    tools: Path = args.tools
    out: Path = args.out
    out.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix="nca-bl-pycmp007."))
    criteria: dict[str, tuple[bool, str]] = {}
    try:
        _, uptime = run(["uptime"])
        _, commit = run(["git", "rev-parse", "HEAD"], cwd=REPO)
        say(f"commit {commit.strip()}  uptime {uptime.strip()}")
        say(f"python {sys.version.split()[0]}  mypy {run([str(tools / 'mypy'), '--version'])[1].strip()}  "
            f"pyright {run([str(tools / 'pyright'), '--version'])[1].strip().splitlines()[-1]}  "
            f"build {run([str(tools / 'pip'), 'show', 'build'])[1].split('Version: ')[1].split()[0]}")
        say(f"sdk/python/src tree sha256 (sorted relative names and bytes of all *.py): "
            f"{tree_sha256(REPO / 'sdk/python/src/nabedra_container_apps')}")

        # 1. build from a copy of sdk/python, so the repository gets no build/ or egg-info
        shutil.copytree(REPO / "sdk/python", tmp / "src", symlinks=False)
        for junk in (tmp / "src").rglob("__pycache__"):
            shutil.rmtree(junk, ignore_errors=True)
        code, built = run([str(tools / "pyproject-build"), "--wheel", "--sdist", "--outdir", str(tmp / "dist"),
                           str(tmp / "src")])
        (out / "build.log").write_text(built[-3000:])
        wheels = sorted((tmp / "dist").glob("*.whl"))
        sdists = sorted((tmp / "dist").glob("*.tar.gz"))
        if code != 0 or len(wheels) != 1 or len(sdists) != 1:
            say(f"BUILD FAILED (exit {code}); see build.log")
            return 2
        wheel, sdist = wheels[0], sdists[0]
        with zipfile.ZipFile(wheel) as z:
            wheel_names = z.namelist()
        with tarfile.open(sdist) as t:
            sdist_names = t.getnames()
        (out / "filelists.txt").write_text(
            f"{wheel.name} sha256 {hashlib.sha256(wheel.read_bytes()).hexdigest()}\n" + "\n".join(wheel_names)
            + f"\n\n{sdist.name} sha256 {hashlib.sha256(sdist.read_bytes()).hexdigest()}\n" + "\n".join(sdist_names) + "\n")
        wheel_typed = [n for n in wheel_names if n.endswith("py.typed")]
        sdist_typed = [n for n in sdist_names if n.endswith("py.typed")]
        say(f"built {wheel.name} ({len(wheel_names)} files) and {sdist.name} ({len(sdist_names)} files)")
        say(f"py.typed in wheel: {wheel_typed}; in sdist: {sdist_typed}")
        criteria["C5 wheel and sdist contain py.typed"] = (
            wheel_typed == ["nabedra_container_apps/py.typed"] and len(sdist_typed) == 1
            and sdist_typed[0].endswith("src/nabedra_container_apps/py.typed"),
            f"wheel {wheel_typed}, sdist {sdist_typed}")

        # 2. fresh environments: one with the wheel as built, one with py.typed deleted (the control)
        def install(name: str, remove_marker: bool) -> Path:
            env = tmp / name
            run([sys.executable, "-m", "venv", str(env)])
            python = env / "bin" / "python"
            code, text = run([str(python), "-m", "pip", "install", "--no-index", "--no-deps", "--quiet", str(wheel)])
            assert code == 0, text
            package = Path(run([str(python), "-I", "-c",
                                "import nabedra_container_apps as n, os; print(os.path.dirname(n.__file__))"])[1].strip())
            if remove_marker:
                (package / "py.typed").unlink()
            return python

        python = install("venv", False)
        control_python = install("venv-control", True)
        _, where = run([str(python), "-I", "-c", "import nabedra_container_apps as n; print(n.__file__, n.__version__)"])
        site = str(Path(where.split()[0]).parent.parent)
        say(f"installed package: {where.strip()}  (python {run([str(python), '--version'])[1].strip()})")
        assert str(REPO) not in where

        empty = tmp / "empty"
        empty.mkdir()
        work = tmp / "work"
        work.mkdir()
        shutil.copy(HERE / "client.py", work / "client.py")
        shutil.copy(HERE / "mistakes.py", work / "mistakes.py")

        # 3. C1: the package itself under mypy --strict, from the installation
        say("\n== C1  mypy --strict -p nabedra_container_apps (installed wheel) ==")
        c1, c1_out = mypy(tools, python, empty, tmp / "cache1", ["-p", "nabedra_container_apps"])
        (out / "mypy-package.txt").write_text(c1_out.replace(site, "<site-packages>"))
        show_errors("mypy package", c1, site)
        in_site = all(file.startswith(site) for file, *_ in c1.errors)
        criteria["C1 mypy --strict -p reports 0 errors"] = (
            len(c1.errors) == 0 and "Success" in c1.summary, f"{len(c1.errors)} errors; {c1.summary}")
        say(f"errors are in the installed tree, not the source tree: {in_site}")

        # supplementary: pyright strict on the installed package, and its public-symbol completeness
        pkg_dir = Path(site)
        p_pkg, p_pkg_out = pyright(tools, python, empty, [str(pkg_dir / "nabedra_container_apps")])
        (out / "pyright-package.txt").write_text(
            f"{p_pkg.summary}\n" + "\n".join(f"{f.replace(site, '<site-packages>')}:{l}: {t[:200]} [{c}]"
                                              for f, l, t, c in p_pkg.errors) + "\n")
        by_rule: dict[str, int] = {}
        for *_, rule in p_pkg.errors:
            by_rule[rule] = by_rule.get(rule, 0) + 1
        say(f"\nsupplementary (not a criterion): pyright strict on the installed package files: {p_pkg.summary}; "
            f"by rule {dict(sorted(by_rule.items(), key=lambda kv: -kv[1]))}; list in pyright-package.txt")
        code, verify = run([str(tools / "pyright"), "--verifytypes", "nabedra_container_apps", "--pythonpath",
                            str(python)], cwd=empty, env={**os.environ, "PYTHONPATH": site})
        (out / "pyright-verifytypes.txt").write_text(verify.replace(site, "<site-packages>"))
        tail = [l.strip() for l in verify.splitlines()
                if re.match(r"\s*(With (known|ambiguous|unknown) type|Type completeness score|Symbols exported)", l)]
        say(f"supplementary (not a criterion): pyright --verifytypes exit {code}: {' | '.join(tail)}; "
            f"full output in pyright-verifytypes.txt")

        # 4. C2/C3: the client script under both checkers, and the reveal_type table
        say("\n== C2  client script under mypy --strict and strict pyright ==")
        surface = inventory(python)
        missing = coverage(HERE / "client.py", surface)
        say(f"calls of the public surface the client does not make: {missing if missing else 'none'}")
        c2m, c2m_out = mypy(tools, python, work, tmp / "cache2", ["client.py"])
        c2p, c2p_out = pyright(tools, python, work, ["client.py"])
        (out / "mypy-client.txt").write_text(c2m_out.replace(site, "<site-packages>"))
        (out / "pyright-client.txt").write_text("\n".join(
            f"{l}: {t}" for l, t in sorted(c2p.reveals.items())) + f"\n{c2p.summary}\n"
            + "\n".join(f"error {f}:{l}: {t} [{c}]" for f, l, t, c in c2p.errors) + "\n")
        show_errors("mypy client", c2m, site)
        show_errors("pyright client", c2p, site)
        criteria["C2 client passes mypy --strict and strict pyright with 0 errors"] = (
            not c2m.errors and not c2p.errors and not missing,
            f"mypy {len(c2m.errors)} errors, pyright {len(c2p.errors)} errors, {len(missing)} calls missing")

        say("\n== C3  reveal_type on the return values ==")
        wanted = markers(HERE / "client.py")
        bad: list[str] = []
        table = []
        for number, tag in sorted(wanted.items()):
            if not tag.startswith("R"):
                continue
            row = [tag, EXPECTED[tag]]
            for label, result in (("mypy", c2m), ("pyright", c2p)):
                shown = result.reveals.get(number)
                row.append(f"{label}={shown}")
                if shown is None or norm(shown) != EXPECTED[tag] or re.search(r"\bAny\b", shown):
                    bad.append(f"{tag} {label}: {shown!r} (record: {EXPECTED[tag]})")
            table.append("  ".join(row))
        (out / "reveal-table.txt").write_text("\n".join(table) + "\n")
        for row in table:
            say("  " + row)
        say(f"{len(table)} reveal_type values per checker; mismatches: {bad if bad else 'none'}")
        criteria[f"C3 {len(table)} reveal_type values print the record's types, none Any"] = (
            not bad and len(table) >= 20, f"{len(table)} values, {len(bad)} mismatches")

        # 5. C4: ten deliberate mistakes
        say("\n== C4  ten deliberate mistakes ==")
        c4m, c4m_out = mypy(tools, python, work, tmp / "cache4", ["mistakes.py"])
        c4p, c4p_out = pyright(tools, python, work, ["mistakes.py"])
        (out / "mypy-mistakes.txt").write_text(c4m_out.replace(site, "<site-packages>"))
        (out / "pyright-mistakes.txt").write_text("\n".join(
            f"error {Path(f).name}:{l}: {t} [{c}]" for f, l, t, c in c4p.errors) + f"\n{c4p.summary}\n")
        lines = markers(HERE / "mistakes.py")
        caught = {"mypy": 0, "pyright": 0}
        for number, tag in sorted(lines.items()):
            row = [tag]
            for label, result in (("mypy", c4m), ("pyright", c4p)):
                hits = [(t, c) for f, l, t, c in result.errors if l == number]
                caught[label] += bool(hits)
                row.append(f"{label}: {'; '.join(f'[{c}] {t[:70]}' for t, c in hits) or 'NOT REPORTED'}")
            say("  " + "  |  ".join(row))
        stray = [(label, l) for label, result in (("mypy", c4m), ("pyright", c4p))
                 for _, l, _, _ in result.errors if l not in lines]
        say(f"reported: mypy {caught['mypy']} of {len(lines)}, pyright {caught['pyright']} of {len(lines)}; "
            f"errors on unmarked lines: {stray if stray else 'none'}")
        criteria["C4 all 10 mistakes reported by both checkers"] = (
            len(lines) == 10 and caught["mypy"] == 10 and caught["pyright"] == 10,
            f"mypy {caught['mypy']}/10, pyright {caught['pyright']}/10, unmarked-line errors {len(stray)}")

        # 6. negative control: the same client check on the install without py.typed
        say("\n== negative control: py.typed deleted from the installed package, same client check ==")
        k_empty = tmp / "work-control"
        k_empty.mkdir()
        shutil.copy(HERE / "client.py", k_empty / "client.py")
        km, km_out = mypy(tools, control_python, k_empty, tmp / "cache-k", ["client.py"])
        kp, kp_out = pyright(tools, control_python, k_empty, ["client.py"])
        (out / "control-mypy-client.txt").write_text(km_out.replace(site, "<site-packages>"))
        (out / "control-pyright-client.txt").write_text(f"{kp.summary}\n" + "\n".join(
            f"error {Path(f).name}:{l}: {t[:200]} [{c}]" for f, l, t, c in kp.errors) + "\n")
        show_errors("mypy client without py.typed", km, site)
        say(f"pyright client without py.typed: {kp.summary}")
        for f, l, t, c in kp.errors[:3]:
            say(f"  {Path(f).name}:{l}: {t[:200]} [{c}]")
        untyped = [e for e in km.errors if e[3] == "import-untyped"]
        control_ok = bool(untyped) and len(km.errors) > len(c2m.errors)
        say(f"control: with py.typed the client has {len(c2m.errors)} mypy errors, without it {len(km.errors)} "
            f"({len(untyped)} import-untyped); pyright {len(c2p.errors)} against {len(kp.errors)}")
        criteria["control: deleting py.typed makes the client check report an untyped import"] = (
            control_ok, f"{len(untyped)} import-untyped; mypy {len(c2m.errors)} -> {len(km.errors)} errors, "
                        f"pyright {len(c2p.errors)} -> {len(kp.errors)}")

        say("\n== result ==")
        for name, (ok, detail) in criteria.items():
            say(f"{'TRUE ' if ok else 'FALSE'} {name}: {detail}")
        (out / "run.log").write_text("\n".join(LOG) + "\n")
        return 0 if all(ok for ok, _ in criteria.values()) else 1
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
