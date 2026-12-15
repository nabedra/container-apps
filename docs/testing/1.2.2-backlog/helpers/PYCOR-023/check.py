#!/usr/bin/env python3
"""PYCOR-023: the package root exports exactly the new interface, measured on the installed wheel.

Order of work (the order matters, and the log shows it):
  1. extract the names from the documents into names-raw.tsv; classify them into names.tsv (nothing of the SDK is read)
  2. build the wheel from a copy of sdk/python, install it in a fresh virtual environment
  3. fresh interpreters (`python -I probe.py ...`): import each documented name from the root, list `__all__`,
     `dir()` of the root and of every module, identity of classes, return types of the public methods
  4. compare; negative control: the same probes and the same comparison on a `cp -rL` copy of the installed package
     in which `Credentials` is re-exported
  5. with --live: the live part (live_probe.py in the client container, with the installed wheel)

Usage: python3 check.py [--out DIR] [--tools DIR] [--live]
Exit 0 when the run completed and the control failed the check that the product passed.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[4]
sys.path.insert(0, str(HERE))
import names_classes as N  # noqa: E402

PACKAGE = "nabedra_container_apps"
EXEMPT = {"webhook", "__version__", "aws"}  # modules and the version string, in `__all__` beside the classes
LOG: list[str] = []


def say(line: str = "") -> None:
    print(line, flush=True)
    LOG.append(line)


def run(cmd: list[str], **kw) -> tuple[int, str]:
    proc = subprocess.run(cmd, capture_output=True, text=True, **kw)
    return proc.returncode, proc.stdout + proc.stderr


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def tree_sha256(src: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(src.rglob("*.py")):
        digest.update(path.relative_to(src).as_posix().encode() + b"\0" + path.read_bytes() + b"\0")
    return digest.hexdigest()


def line_of(rel: str, number: int) -> str:
    return (REPO / rel).read_text(encoding="utf-8").splitlines()[number - 1]


def grep_docs(name: str) -> list[str]:
    """Every place in the documents of this run (the sources, the 1.1.0 plan, API v3, the root README, the reading
    table) where the word stands, as file:line."""
    files = list(N_DOCS) + [p.relative_to(REPO).as_posix() for p in sorted((REPO / "plans/1.1.0").rglob("*.md"))]
    files += ["docs/api/v3.md", "README.md", "docs/testing/1.2.2-backlog/README.md"]
    found = []
    for rel in files:
        path = REPO / rel
        if not path.exists():
            continue
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if re.search(rf"(?<![\w.]){re.escape(name)}(?!\w)", line):
                found.append(f"{rel}:{number}")
    return found


def code_lines(name: str) -> list[str]:
    """Lines of the source tree where the name is exported or defined (for the findings)."""
    found = []
    src = REPO / "sdk/python/src/nabedra_container_apps"
    for path in sorted(src.glob("*.py")):
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if re.search(rf'^\s*"{re.escape(name)}",\s*$', line) or re.match(rf"class {re.escape(name)}\b", line):
                found.append(f"sdk/python/src/nabedra_container_apps/{path.name}:{number}")
    return found


N_DOCS = __import__("extract_names").DOCS_12


def probe(python: Path, *args: str) -> dict:
    code, text = run([str(python), "-I", str(HERE / "probe.py"), *args])
    if code != 0:
        raise SystemExit(f"probe {args[:2]} failed ({code}): {text[-800:]}")
    return json.loads(text.strip().splitlines()[-1])


def evaluate(table: dict[str, dict], imports: dict[str, dict], removed_imports: dict[str, dict], inv: dict) -> dict:
    """The comparison. It is the same code for the product and for the control."""
    expected = {n for n, row in table.items() if row["class"] in ("EXPORTED", "RETURNED")}
    all_names = inv["all"]
    in_all = set(all_names)
    removed = (set(N.RECORD_REMOVED) - N.RETURNED) | set(N.REMOVED_12)
    hits = sorted((mod, name) for mod, names in inv["modules"].items() for name in names if name in removed)
    reachable = sorted(n for n, r in removed_imports.items() if r["ok"] and n in removed)
    identity_bad = sorted(n for n, e in inv["identity"].items() if e["kind"] == "class" and not e.get("same_object"))
    missing = sorted(n for n, e in inv["identity"].items() if e["kind"] == "NoneType")
    unexported_returns = sorted({r["class"] for r in inv["returns"] if "class" in r and r["root_name"] is None})
    return {
        "expected_names": len(expected),
        "import_failures": sorted(n for n in expected if not imports[n]["ok"]),
        "import_failures_among_block_names": sorted(n for n in expected if table[n]["block"] and not imports[n]["ok"]),
        "block_names": sum(1 for n in expected if table[n]["block"]),
        "docs_not_in_all": sorted(expected - in_all),
        "all_not_in_docs": sorted(in_all - expected - EXEMPT),
        "duplicates_in_all": sorted({n for n in all_names if all_names.count(n) > 1}),
        "removed_in_dir": hits,
        "removed_importable_from_root": reachable,
        "removed_checked": len(removed),
        "modules_scanned": len(inv["modules"]),
        "module_import_failures": inv["module_import_failures"],
        "class_not_same_object": identity_bad,
        "reach_methods": inv["reach"]["methods"], "reach_classes": len(inv["reach"]["classes"]),
        "reach_not_at_root": sorted(c["class"] for c in inv["reach"]["classes"] if not c["same_at_root"]),
        "reach_errors": inv["reach"]["errors"],
        "error_subclasses_not_mapped": error_mapping(inv),
        "all_names_without_object": missing,
        "returned_classes_not_in_all": unexported_returns,
        "return_hint_errors": [r for r in inv["returns"] if "error" in r],
    }


def error_mapping(inv: dict) -> dict:
    """The record's 13 error subclasses, turned into names by the reading table, against the direct subclasses of
    ContainerAppsError that `__all__` holds."""
    mapped = sorted({N.ERROR_TABLE.get(n, n) for n in N.RECORD_ERRORS})
    found = sorted(n for n, e in inv["identity"].items() if e.get("kind") == "class" and "ContainerAppsError" in e.get("bases", []))
    return {"mapped": mapped, "found": found, "missing": sorted(set(mapped) - set(found)), "extra": sorted(set(found) - set(mapped))}


def verdicts(ev: dict) -> dict[str, bool]:
    return {
        "S1 every documented name imports from the root (0 failures)": not ev["import_failures"],
        "S2 set difference with __all__ empty both ways (webhook and __version__ apart)":
            not ev["docs_not_in_all"] and not ev["all_not_in_docs"],
        "S3 no removed or deferred name in dir() of the root or any module, none importable":
            not ev["removed_in_dir"] and not ev["removed_importable_from_root"],
        "S4 each exported class is the type the methods return (same object, none unexported)":
            not ev["class_not_same_object"] and not ev["returned_classes_not_in_all"] and not ev["return_hint_errors"],
        "S5 every class in the return type of every public method of Cluster and the collections (element types, "
        "transitively) imports from the root as the same object":
            not ev["reach_not_at_root"] and not ev["reach_errors"] and ev["reach_classes"] > 0,
        "S6 the record's 13 error subclasses, through the reading table, are the subclasses `__all__` holds":
            not ev["error_subclasses_not_mapped"]["missing"] and not ev["error_subclasses_not_mapped"]["extra"],
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default=str(HERE.parents[1] / "evidence/assets/PYCOR-023"))
    parser.add_argument("--tools", default=str(Path.home() / "nca123/venv/bin"))
    parser.add_argument("--live", action="store_true")
    args = parser.parse_args()
    out, tools = Path(args.out), Path(args.tools)
    out.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix="pycor023-"))
    results: dict[str, object] = {}
    try:
        commit = run(["git", "rev-parse", "HEAD"], cwd=REPO)[1].strip()
        say(f"PYCOR-023  commit {commit}  python {sys.version.split()[0]}  uptime {open('/proc/loadavg').read().split()[0:3]}")
        say(f"sdk/python/src tree sha256 {tree_sha256(REPO / 'sdk/python/src/nabedra_container_apps')}")

        # 1. the names, from the documents only
        raw = out / "names-raw.tsv"
        code, text = run([sys.executable, str(HERE / "extract_names.py"), str(REPO), str(raw)])
        say(f"STEP 1 {text.strip()}  sha256 {sha256(raw)[:16]}  (written before any comparison with __all__)")
        rows = [line.split("\t") for line in raw.read_text(encoding="utf-8").splitlines()[1:]]
        table: dict[str, dict] = {}
        for name, first, n12, n11, block, places in rows:
            cls, note = N.classify(name)
            table[name] = {"class": cls, "note": note, "first": first, "n12": int(n12), "n11": int(n11),
                           "block": block == "block", "places": places}
        unclassified = [n for n, r in table.items() if r["class"] == "UNCLASSIFIED"]
        if unclassified:
            say(f"UNCLASSIFIED tokens: {unclassified}")
            return 2
        with (out / "names.tsv").open("w", encoding="utf-8") as handle:
            handle.write("name\tclass\tfirst_place\tplaces_1_2\tplaces_1_1\tin_code_block\tnote\tplaces\n")
            for name in sorted(table):
                r = table[name]
                handle.write(f"{name}\t{r['class']}\t{r['first']}\t{r['n12']}\t{r['n11']}\t"
                             f"{'block' if r['block'] else 'span'}\t{r['note']}\t{r['places']}\n")
        counts: dict[str, int] = {}
        for r in table.values():
            counts[r["class"]] = counts.get(r["class"], 0) + 1
        say(f"STEP 1 classes: {counts}")
        expected = sorted(n for n, r in table.items() if r["class"] in ("EXPORTED", "RETURNED"))
        in_blocks = [n for n in expected if table[n]["block"]]
        say(f"STEP 1 names expected at the root: {len(expected)}; shown in a fenced block: {len(in_blocks)}; "
            f"only in inline code: {len(expected) - len(in_blocks)}")

        # the quotes behind the removals must stand on the lines they cite
        quotes = dict(N.REMOVED_12)
        quotes["Job (returned)"] = N.JOB_RETURNED
        quotes["Job (removed in 1.1)"] = N.JOB_REMOVED_IN_11
        for stale, items in N.STALE_WORDING.items():
            for i, (f, ln, q) in enumerate(items):
                quotes[f"{stale} (stale wording {i + 1})"] = (f, ln, q)
        bad_quotes = [k for k, (f, ln, q) in quotes.items() if q not in line_of(f, ln)]
        say(f"STEP 1 quotes checked against their lines: {len(quotes)}, wrong: {bad_quotes}")
        if bad_quotes:
            return 2
        quote_lines = [f"{k}\t{f}:{ln}\t{line_of(f, ln).strip()[:240]}" for k, (f, ln, q) in sorted(quotes.items())]
        (out / "removed-quotes.tsv").write_text("name\tplace\tline\n" + "\n".join(quote_lines) + "\n", encoding="utf-8")
        removed_now = (set(N.RECORD_REMOVED) - N.RETURNED) | set(N.REMOVED_12)
        say(f"STEP 1 removed list: record {len(N.RECORD_REMOVED)} - Job + 1.2 itself {len(N.REMOVED_12)} = {len(removed_now)}")

        # 2. build and install
        shutil.copytree(REPO / "sdk/python", tmp / "src", symlinks=False)
        for junk in (tmp / "src").rglob("__pycache__"):
            shutil.rmtree(junk, ignore_errors=True)
        code, built = run([str(tools / "pyproject-build"), "--wheel", "--outdir", str(tmp / "dist"), str(tmp / "src")])
        wheels = sorted((tmp / "dist").glob("*.whl"))
        if code != 0 or len(wheels) != 1:
            say(f"BUILD FAILED {built[-600:]}")
            return 2
        wheel = wheels[0]
        with zipfile.ZipFile(wheel) as z:
            files = z.namelist()
        say(f"STEP 2 wheel {wheel.name} sha256 {sha256(wheel)} ({len(files)} files)")
        env = tmp / "venv"
        run([sys.executable, "-m", "venv", str(env)])
        python = env / "bin/python"
        code, text = run([str(python), "-m", "pip", "install", "--no-index", "--no-deps", "--quiet", str(wheel)])
        if code != 0:
            say(f"INSTALL FAILED {text}")
            return 2
        package = Path(run([str(python), "-I", "-c", f"import {PACKAGE} as n, os; print(os.path.dirname(n.__file__))"])[1].strip())
        say(f"STEP 2 installed in {package.relative_to(tmp)} (a fresh venv, python {run([str(python), '-V'])[1].strip()})")
        results["wheel_sha256"] = sha256(wheel)
        results["site_packages"] = str(package.parent)

        # 3. probes, one fresh interpreter each
        def import_all(py: Path, root: str | None) -> tuple[dict, dict]:
            extra = [root] if root else []
            doc = {n: probe(py, "import", n, *extra) for n in expected}
            gone = {n: probe(py, "import", n, *extra) for n in sorted(removed_now | {"Job"})}
            return doc, gone

        imports, removed_imports = import_all(python, None)
        say(f"STEP 3 fresh interpreter, `from {PACKAGE} import X` for {len(imports)} documented names: "
            f"{sum(1 for r in imports.values() if r['ok'])} import, failures {sorted(n for n, r in imports.items() if not r['ok'])}")
        say(f"STEP 3 the same for {len(removed_imports)} removed names (Job included): importable "
            f"{sorted(n for n, r in removed_imports.items() if r['ok'])}")
        inv = probe(python, "inventory")
        (out / "inventory.json").write_text(json.dumps(inv, indent=1, sort_keys=True), encoding="utf-8")
        (out / "imports.json").write_text(json.dumps({"documented": imports, "removed": removed_imports},
                                                     indent=1, sort_keys=True), encoding="utf-8")
        say(f"STEP 3 package imported from {inv['package_dir'].replace(str(tmp), '<tmp>')}; "
            f"__all__ has {len(inv['all'])} names; version {inv['version']}; {len(inv['modules'])} modules walked; "
            f"import failures {inv['module_import_failures']}")
        mods = sorted(inv["modules"])
        say("STEP 3 modules: " + ", ".join(m.replace(PACKAGE + ".", "") if m != PACKAGE else "<root>" for m in mods))
        ev = evaluate(table, imports, removed_imports, inv)
        v = verdicts(ev)
        (out / "evaluation.json").write_text(json.dumps(ev, indent=1, sort_keys=True), encoding="utf-8")
        for k, flag in v.items():
            say(f"VERDICT {'TRUE ' if flag else 'FALSE'} {k}")
        say(f"  import_failures={ev['import_failures']}  among the {ev['block_names']} names shown in a fenced block: "
            f"{ev['import_failures_among_block_names']}")
        say(f"  docs_not_in_all={ev['docs_not_in_all']}")
        say(f"  all_not_in_docs={ev['all_not_in_docs']}")
        say(f"  removed_in_dir={ev['removed_in_dir']}  removed_importable_from_root={ev['removed_importable_from_root']}  "
            f"(removed names checked: {ev['removed_checked']}, modules scanned: {ev['modules_scanned']})")
        say(f"  reach: {ev['reach_methods']} public methods and properties of Cluster, the collections and what they return, "
            f"{ev['reach_classes']} package classes named in their return types, not importable as the same object: "
            f"{ev['reach_not_at_root']}, annotation errors {len(ev['reach_errors'])}")
        say(f"  error subclasses, record 13 through the table: {ev['error_subclasses_not_mapped']}")
        say(f"  returned_classes_not_in_all={ev['returned_classes_not_in_all']}  class_not_same_object={ev['class_not_same_object']}"
            f"  hint_errors={len(ev['return_hint_errors'])}")
        root_public_not_all = sorted(n for n in inv["root_dir"] if not n.startswith("_") and n not in set(inv["all"]))
        say(f"  public attributes of the root that are not in __all__: {root_public_not_all}")
        errors_sub = sorted(n for n, e in inv["identity"].items() if e.get("kind") == "class" and "ContainerAppsError" in e.get("bases", []))
        say(f"  direct subclasses of ContainerAppsError in __all__: {len(errors_sub)} {errors_sub}")
        results.update(evaluation=ev, verdicts=v, root_public_not_all=root_public_not_all, error_subclasses=errors_sub)

        # 4. negative control: a copy (cp -rL) of the installed package with Credentials re-exported
        ctrl = tmp / "control"
        ctrl.mkdir()
        code, text = run(["cp", "-rL", str(package), str(ctrl / PACKAGE)])
        if code != 0:
            say(f"cp FAILED {text}")
            return 2
        init = ctrl / PACKAGE / "__init__.py"
        init.write_text(init.read_text() + "\nfrom .aws import _Credentials as Credentials  # control\n__all__ += [\"Credentials\"]\n")
        c_imports, c_removed = import_all(python, str(ctrl))
        c_inv = probe(python, "inventory", str(ctrl))
        c_ev = evaluate(table, c_imports, c_removed, c_inv)
        c_v = verdicts(c_ev)
        (out / "control-evaluation.json").write_text(json.dumps(c_ev, indent=1, sort_keys=True), encoding="utf-8")
        say(f"CONTROL package {c_inv['package_dir'].replace(str(tmp), '<tmp>')} with `from .aws import _Credentials as Credentials` and "
            f"`__all__ += ['Credentials']`")
        for k, flag in c_v.items():
            say(f"CONTROL {'TRUE ' if flag else 'FALSE'} {k}  (product: {'TRUE' if v[k] else 'FALSE'})")
        say(f"  control removed_in_dir={c_ev['removed_in_dir']}  removed_importable_from_root={c_ev['removed_importable_from_root']}")
        say(f"  control all_not_in_docs={c_ev['all_not_in_docs']}")
        control_ok = (v["S3 no removed or deferred name in dir() of the root or any module, none importable"]
                      and not c_v["S3 no removed or deferred name in dir() of the root or any module, none importable"]
                      and ("Credentials" in c_ev["all_not_in_docs"]) and ("Credentials" not in ev["all_not_in_docs"]))
        say(f"CONTROL {'FAILS the check the product passes (S3), and Credentials joins the set difference (S2)' if control_ok else 'DID NOT BEHAVE AS EXPECTED'}")
        results["control_ok"] = control_ok
        results["control_evaluation"] = c_ev

        # second control: the export of LogStream removed from a copy; the return-type checks (S4, S5) must fail
        ctrl2 = tmp / "control2"
        ctrl2.mkdir()
        run(["cp", "-rL", str(package), str(ctrl2 / PACKAGE)])
        init2 = ctrl2 / PACKAGE / "__init__.py"
        kept = [line for line in init2.read_text().splitlines() if "LogStream" not in line]
        init2.write_text("\n".join(kept) + "\n")
        d_imports, d_removed = import_all(python, str(ctrl2))
        d_inv = probe(python, "inventory", str(ctrl2))
        d_ev = evaluate(table, d_imports, d_removed, d_inv)
        d_v = verdicts(d_ev)
        say("CONTROL 2 package copy without the two `LogStream` lines of `__init__.py`")
        for k, flag in d_v.items():
            say(f"CONTROL 2 {'TRUE ' if flag else 'FALSE'} {k}  (product: {'TRUE' if v[k] else 'FALSE'})")
        say(f"  control 2 reach_not_at_root={d_ev['reach_not_at_root']}  returned_classes_not_in_all={d_ev['returned_classes_not_in_all']}")
        control2_ok = v[[k for k in v if k.startswith("S5")][0]] and not d_v[[k for k in v if k.startswith("S5")][0]]
        say(f"CONTROL 2 {'FAILS S5 (and S4), which the product passes' if control2_ok else 'DID NOT BEHAVE AS EXPECTED'}")
        results["control2_ok"] = control2_ok

        # findings: every difference, with the document line and the code line
        write_findings(out, table, ev, inv, root_public_not_all, errors_sub)

        # 5. live
        if args.live:
            site = tmp / "wheelsite"
            code, text = run([str(python), "-m", "pip", "install", "--no-index", "--no-deps", "--quiet", "--target", str(site), str(wheel)])
            prefix = os.environ["LIVE_PREFIX"]
            run(["docker", "exec", f"{prefix}-client", "rm", "-rf", "/wheel"])
            code, text = run(["docker", "cp", str(site), f"{prefix}-client:/wheel"])
            if code != 0:
                say(f"docker cp FAILED {text}")
                return 2
            # a throwaway self-signed certificate for the `certificates` calls (kept outside the repository)
            certdir = tmp / "cert"
            certdir.mkdir()
            code, text = run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "30", "-subj",
                              "/CN=pycor023.example.com", "-addext", "subjectAltName=DNS:pycor023.example.com",
                              "-keyout", str(certdir / "key.pem"), "-out", str(certdir / "cert.pem")])
            if code == 0:
                run(["docker", "exec", f"{prefix}-client", "rm", "-rf", "/cert"])
                run(["docker", "cp", str(certdir), f"{prefix}-client:/cert"])
            live = Path.home() / "nca123/bin/live"
            with (HERE / "live_probe.py").open() as script:
                proc = subprocess.run([str(live), "client", "m2", "env", "PYTHONPATH=/wheel", "python3", "-"],
                                      stdin=script, capture_output=True, text=True)
            (out / "live.log").write_text(proc.stdout + proc.stderr, encoding="utf-8")
            summary = [l for l in proc.stdout.splitlines() if l.startswith("SUMMARY ")]
            calls = [json.loads(l[5:]) for l in proc.stdout.splitlines() if l.startswith("CALL ")]
            say(f"STEP 5 live: client exit {proc.returncode}; {len(calls)} calls made; {summary[-1] if summary else 'no SUMMARY'}")
            results["live"] = {"calls": calls, "summary": summary[-1] if summary else None, "exit": proc.returncode}
        (out / "results.json").write_text(json.dumps(results, indent=1, sort_keys=True, default=str), encoding="utf-8")
        return 0 if control_ok and control2_ok else 1
    finally:
        (out / "run.log").write_text("\n".join(LOG) + "\n", encoding="utf-8")
        shutil.rmtree(tmp, ignore_errors=True)


def write_findings(out: Path, table: dict, ev: dict, inv: dict, root_public: list[str], error_subclasses: list[str]) -> None:
    lines = ["# Differences (and observations) between the documents and the package root", "",
             "Each row: what differs, the document line, the code line. Which side looks stale is a reading, not a decision.", ""]
    n = 0

    def add(what: str, doc: str, code: str, stale: str) -> None:
        nonlocal n
        n += 1
        lines.extend([f"## {"Observation" if what.startswith("public attributes") else "D" + str(n)}. {what}", "", f"- document: {doc}", f"- code: {code}", f"- looks stale: {stale}", ""])

    for name in ev["docs_not_in_all"]:
        places = table[name]["places"]
        add(f"`{name}` is documented as an SDK name and is not in `__all__` (and does not import)", places,
            "; ".join(code_lines("ValidationError")) or "-",
            "the plans (plans/1.2.1, plans/1.2.2): sdk/python/README.md:96 and docs/release-1.2.2.md use `ValidationError` for the same case")
    for name in ev["all_not_in_docs"]:
        mentions = grep_docs(name)
        in_code = "; ".join(code_lines(name)) or "-"
        if name == "aws":
            add("`aws` is in `__all__`; the record lists only `webhook` and `__version__` apart from the classes",
                "plans/1.2.0/jobs.md:63 `from nabedra_container_apps import aws`; " + ", ".join(mentions[:4]), in_code,
                "the record (written before `aws.infra` and `IAM` were in the package)")
        else:
            add(f"`{name}` is in `__all__` and no document of the sources names it",
                "no signature, result-type block or inline code span names it" + ("; the word stands in prose or tables only at " + ", ".join(mentions[:4]) if mentions else "; no line of the sources contains the word"), in_code,
                "the documents look incomplete: the class was added in 1.2 with its collection and no document names it")
    for cls in ev["returned_classes_not_in_all"]:
        short = cls.rsplit(".", 1)[-1]
        owners = sorted({r["where"] for r in inv["returns"] if r.get("class") == cls})
        add(f"`{short}` is returned by {', '.join(owners)} and is not in `__all__`",
            "named nowhere: " + (", ".join(grep_docs(short)) or "no document mentions it"),
            "; ".join(code_lines(short)) or cls, "the documents and the export list are both silent; the type is public in effect")
    mapping = ev["error_subclasses_not_mapped"]
    if mapping["missing"] or mapping["extra"]:
      add(f"`ContainerAppsError` has {len(error_subclasses)} direct subclasses in `__all__`, the record's 13 map to {mapping['mapped']}",
        "record sentence only (13 = ValidationError, AuthenticationError, ForbiddenError, NotFoundError, ConflictError, UnavailableError, "
        "TransportError, UnknownOutcomeError, TimeoutError, DeploymentFailedError, SupersededError, DeploymentStoppedError, CursorExpiredError); "
        "plans/1.2.0/cluster.md:123 and the reading table fold four of them into `WaitTimeoutError` and `DeploymentError`",
        "sdk/python/src/nabedra_container_apps/errors.py (" + ", ".join(error_subclasses) + ")",
        "the record's number (the reading table changes names, not this count)")
    if root_public:
        add("public attributes of the root that are not in `__all__`: " + ", ".join(f"`{x}`" for x in root_public),
            "none of the sources talks about them", "sdk/python/src/nabedra_container_apps/__init__.py (submodules imported by `from .x import`)",
            "neither; the record asks about `__all__` and the names themselves")
    (out / "findings.md").write_text("\n".join(lines), encoding="utf-8")
    say(f"FINDINGS {n} written to findings.md")


if __name__ == "__main__":
    raise SystemExit(main())
