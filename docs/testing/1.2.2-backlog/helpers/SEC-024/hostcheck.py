#!/usr/bin/env python3
"""SEC-024, host side (WSL): looks into the machine containers of the live cluster.

    hostcheck.py containers           printenv of every api and web container, compared with the values
    hostcheck.py search LABEL         searches every machine for the values (raw, base64, hex), prints hits
    hostcheck.py control              planted files, a wrong expected value: the search and the compare can fail
    hostcheck.py leak-check           stops if a value is in a file of the out directory

The values are read from $VALUES_FILE and never printed; they go to the machines only on stdin.
"""
import base64
import binascii
import json
import os
import re
import subprocess
import sys
import uuid

PREFIX = os.environ.get("LIVE_PREFIX", "nca-bl-sec024")
MACHINES = ["m1", "m2", "m3", "m4"]
VALUES = json.load(open(os.environ["VALUES_FILE"]))
V1, V2 = VALUES["db"], VALUES["db-pad"]
HERE = os.path.dirname(os.path.abspath(__file__))
# Where to look: the record names /var/lib/nca; the others are the inner Docker's data directory and the rest of
# the places a machine keeps state (checked with `docker info`: DockerRootDir is /var/lib/docker).
NCA = ["/var/lib/nca"]
DOCKER = ["/var/lib/docker"]
OTHER = ["/run", "/tmp", "/var/tmp", "/etc", "/root", "/home", "/opt", "/srv", "/var/log", "/var/cache", "/var/spool"]


def b64_forms(raw: bytes):
    """Standard and URL-safe base64 of the value: the whole value, and its inner full groups at each of the three
    alignments (the first and last group depend on the neighbouring bytes, so they are left out)."""
    out = {"b64-whole": base64.b64encode(raw).decode(), "b64url-whole": base64.urlsafe_b64encode(raw).decode()}
    for k in range(3):
        enc = base64.b64encode(b"\0" * k + raw).decode()
        groups = len(enc) // 4
        out[f"b64-offset{k}"] = enc[4:(groups - 1) * 4]
        enc = base64.urlsafe_b64encode(b"\0" * k + raw).decode()
        out[f"b64url-offset{k}"] = enc[4:(groups - 1) * 4]
    return out


def forms(name, value):
    raw = value.encode()
    f = {f"{name}:raw": value, f"{name}:hex": binascii.hexlify(raw).decode()}
    f.update({f"{name}:{k}": v for k, v in b64_forms(raw).items()})
    assert all(len(v) >= 40 for v in f.values())
    return f


FORMS = {**forms("db", V1), **forms("db-pad", V2)}


def sh(args, input=None, check=False):
    return subprocess.run(args, input=input, capture_output=True, check=check)


def on(machine, *cmd, input=None):
    return sh(["docker", "exec", "-i", f"{PREFIX}-{machine}", *cmd], input=input)


def search(machine, dirs, patterns=None):
    """Hits as {path: count} and the number of files scanned: grep -ac (counts lines, binary files and SQLite files read as text)."""
    pats = "\n".join((patterns or FORMS).values()).encode() + b"\n"
    script = ("grep -rFac -s --devices=skip -f /dev/stdin \"$@\" | awk '{n++; c=$0; sub(/.*:/, \"\", c); if (c+0 > 0) print} "
              "END {print \"SCANNED_FILES \" n+0}'")
    p = on(machine, "sh", "-c", script, "sh", *dirs, input=pats)
    hits, scanned = {}, None
    for line in p.stdout.decode("utf-8", "replace").splitlines():
        if line.startswith("SCANNED_FILES "):
            scanned = int(line.split()[1])
        else:
            path, _, count = line.rpartition(":")
            hits[path] = int(count)
    return hits, scanned


def container_names(machine):
    p = on(machine, "docker", "ps", "-a", "--no-trunc", "--format", "{{.ID}} {{.Names}}")
    return {i: n for i, n in (l.split(" ", 1) for l in p.stdout.decode().splitlines())}


def which_forms(machine, path):
    """Which forms of the values occur in one file (one grep per form, the pattern on stdin)."""
    found = []
    for label, pat in FORMS.items():
        p = on(machine, "grep", "-Fac", "-f", "/dev/stdin", path, input=pat.encode() + b"\n")
        if p.stdout.strip() not in (b"", b"0"):
            found.append(label)
    return found


def same(actual: bytes, expected: str) -> bool:
    """printenv prints the value and one newline: byte-for-byte comparison."""
    return actual == expected.encode() + b"\n"


def line(tag, **data):
    print(tag + " " + json.dumps(data, sort_keys=True), flush=True)


def containers():
    for m in MACHINES:
        for cid, name in container_names(m).items():
            if not re.match(r"nca-(api|web)-main-\d+-g\d+$", name):
                continue
            kind = name.split("-")[1]
            r1 = on(m, "docker", "exec", cid, "printenv", "DB_PASS")
            r2 = on(m, "docker", "exec", cid, "printenv", "DB_PAD")
            env = on(m, "docker", "exec", cid, "env").stdout
            names_with_value = sorted(l.split(b"=", 1)[0].decode() for l in env.split(b"\n")
                                      if any(v.encode() in l for v in (V1, V2)))
            inspect = on(m, "docker", "inspect", "--format", "{{json .Config.Env}}", cid).stdout
            env_json = json.loads(inspect)
            line("CONTAINER", machine=m, name=name, app=kind,
                 printenv_DB_PASS_exit=r1.returncode, printenv_DB_PASS_equals_value=same(r1.stdout, V1),
                 printenv_DB_PASS_bytes=len(r1.stdout),
                 printenv_DB_PAD_exit=r2.returncode, printenv_DB_PAD_equals_value=same(r2.stdout, V2),
                 printenv_DB_PAD_bytes=len(r2.stdout),
                 variables_holding_a_value=names_with_value,
                 docker_inspect_Config_Env_has_DB_PASS=f"DB_PASS={V1}" in env_json,
                 docker_inspect_Config_Env_has_DB_PAD=f"DB_PAD={V2}" in env_json)


def do_search(label):
    line("SEARCH", label=label, forms=sorted(FORMS), form_lengths={k: len(v) for k, v in FORMS.items()})
    total_nca = 0
    for m in MACHINES:
        names = container_names(m)
        for group, dirs in (("var-lib-nca", NCA), ("var-lib-docker", DOCKER), ("other-state-dirs", OTHER)):
            hits, scanned = search(m, dirs)
            size = on(m, "du", "-sb", *dirs).stdout.decode().split("\n")[-2:-1]
            attributed = []
            for path, count in sorted(hits.items()):
                cid = (re.search(r"[0-9a-f]{64}", path) or [None])[0] if re.search(r"[0-9a-f]{64}", path) else None
                attributed.append({"path": path, "lines": count, "container": names.get(cid) if cid else None,
                                   "forms": which_forms(m, path)})
            if group == "var-lib-nca":
                total_nca += len(hits)
            line("RESULT", label=label, machine=m, group=group, dirs=dirs, files_scanned=scanned,
                 du_sb_last_line=size, hits=len(hits), hit_files=attributed)
    line("TOTAL", label=label, hits_under_var_lib_nca_all_machines=total_nca)


def control():
    # 1. Planted files under /var/lib/nca of m3: the search must find them (raw, base64 at offset 2, binary with NULs).
    m = "m3"
    plant = {
        "plant-raw": V1.encode() + b"\n",
        "plant-b64": base64.b64encode(b"zz" + V1.encode() + b"z"),
        "plant-bin": b"\x00\x01SQLite format 3\x00" + V2.encode() + b"\x00\xff",
    }
    before, _ = search(m, NCA)
    for name, data in plant.items():
        on(m, "sh", "-c", f"cat > /var/lib/nca/{name}.sec024", input=data)
    after, _ = search(m, NCA)
    found = {os.path.basename(p): c for p, c in after.items() if p.endswith(".sec024")}
    line("CONTROL_PLANTED", machine=m, hits_before=len(before), hits_after_planting=len(after), found=found,
         all_three_found=sorted(found) == sorted(f"{n}.sec024" for n in plant))
    on(m, "sh", "-c", "rm -f /var/lib/nca/*.sec024")
    final, _ = search(m, NCA)
    line("CONTROL_REMOVED", machine=m, hits_after_removal=len(final))
    # 2. A wrong expected value: the compare used for printenv must say no for the same actual bytes.
    cid = next(i for i, n in container_names("m1").items() if n.startswith("nca-api-main-0"))
    actual = on("m1", "docker", "exec", cid, "printenv", "DB_PASS").stdout
    wrong = base64.b64encode(os.urandom(48)).decode()
    line("CONTROL_WRONG_VALUE", right_value_matches=same(actual, V1), wrong_value_matches=same(actual, wrong),
         value_without_newline_matches=same(actual[:-1], V1), other_secret_value_matches=same(actual, V2))
    # 3. The same search with patterns that are not in the cluster finds nothing, so a hit is not an artefact of the flags.
    other = forms("x", base64.b64encode(os.urandom(48)).decode())
    hits, scanned = search("m1", NCA + DOCKER, other)
    line("CONTROL_RANDOM_PATTERNS", machine="m1", hits=len(hits), files_scanned=scanned)


def leak_check():
    bad = []
    for root in (os.path.join(HERE, "out"),):
        for dirpath, _, files in os.walk(root):
            for f in files:
                data = open(os.path.join(dirpath, f), "rb").read()
                if any(v.encode() in data for v in FORMS.values()):
                    bad.append(os.path.join(dirpath, f))
    print("LEAK_CHECK " + json.dumps({"files_with_a_value": bad}))
    return 1 if bad else 0


if __name__ == "__main__":
    cmd = sys.argv[1]
    sys.exit({"containers": lambda: containers(), "search": lambda: do_search(sys.argv[2]), "control": lambda: control(),
              "leak-check": leak_check}[cmd]() or 0)
