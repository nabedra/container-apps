"""The 1.2.6 copies of the VUPD checks, made at run time from the 1.2.4 ones so that each change is stated here.

    vupd.py RECORD LEG      writes docs/testing/1.2.6/daemon/.vupd-LEG and prints it (run from the root)

LEG `from125`: release/1.2.5 at 5deee38c, updated to this 1.2.6. The scripts already speak of 1.2.5 and 1.2.6.
LEG `to127`:   this 1.2.6, updated to the same build calling itself 1.2.7. Every version the scripts name is one
               higher (1.2.4 to 1.2.7 become 1.2.5 to 1.2.8); versions inside a path stay.
In both, the pin to the daemon of 982a4fc9 goes: the builds are the ones the headers of aws.sh name.
"""
import pathlib
import re
import shutil
import subprocess
import sys

record, leg = sys.argv[1:3]
assert leg in ("from125", "to127")
old = pathlib.Path("docs/testing/1.2.4/daemon/helpers")
new = pathlib.Path(f"docs/testing/1.2.6/daemon/.vupd-{leg}")  # as deep as helpers/: the scripts count the levels
shutil.rmtree(new, ignore_errors=True)
for folder in ("shared", record):
    shutil.copytree(old / folder, new / folder)


def edit(name, pattern, replacement):
    path = new / name
    text, count = re.subn(pattern, replacement, path.read_text())
    assert count == 1, (name, pattern, count)
    path.write_text(text)


under_test = "5deee38c" if leg == "from125" else "HEAD"
under_test = subprocess.run(["git", "rev-parse", f"{under_test}^{{commit}}" if under_test != "HEAD" else "HEAD"],
                            capture_output=True, text=True, check=False).stdout.strip() or under_test
edit("shared/final/aws.sh", r"(?s)    # The checks name the versions.*?>\"\$UPD/REF\"\n",
     f'    echo {under_test} >"$UPD/REF"\n')
if record == "VUPD-001":
    edit(f"{record}/final/run.sh", r"grep -q '\^982a4fc9' \"\$UPD/REF\" \|\| die \"[^\"]*\"", 'grep -q . "$UPD/REF" || die "no rel/updF/REF"')

if record == "VUPD-002":
    # E5's window edge: a named time counts as a slot only when 10 s of the window follow it, but a request counts as
    # soon as it is in the window. A check named 9.8 s before the end was therefore "unmatched", though the daemon
    # had named its time. A request now has to be at any named time; each full slot still needs exactly one.
    edit(f"{record}/final/analyze.py",
         r'unmatched = \[e\["t"\] for e in requests if not any\(abs\(e\["t"\] - s\) <= 10 for s in slots\)\]',
         'unmatched = [e["t"] for e in requests\n'
         '                 if not any(abs(e["t"] - r["update"]["next_check"]) <= 10 for r in run.reads)]')

for path in new.rglob("*"):
    if path.suffix not in (".sh", ".py"):
        continue
    text = path.read_text().replace("docs/testing/1.2.4/daemon/helpers/", f"{new.as_posix()}/")
    if path.suffix == ".sh" and path.name != "in_machine.sh":
        # The host is Ubuntu 26.04: its date (uutils 0.10.0) drops the leading zeros of `%3N`, so one stamp in ten
        # was up to 0.9 s late. bash's own clock is right. in_machine.sh runs in a Debian machine, with GNU date.
        text = text.replace("$(date +%s.%3N)", "$(printf '%.3f' \"$EPOCHREALTIME\")")
        text = text.replace("date +%s.%3N >", "printf '%.3f\\n' \"$EPOCHREALTIME\" >")
    if leg == "to127":
        text = re.sub(r"(?<![/\d.])1\.2\.([4-7])(?!\d)", lambda m: f"1.2.{int(m[1]) + 1}", text)
        # The same versions written as patterns, with a backslash before each dot: the sed of VUPD-003's case 2 and
        # the messages it expects for 6a, 6b and 7. Left as they were, case 2 changed no byte and was a good release.
        text = re.sub(r"(?<![/\d.])1\\\.2\\\.([4-7])(?!\d)", lambda m: f"1\\.2\\.{int(m[1]) + 1}", text)
    path.write_text(text)
print(new.as_posix())
