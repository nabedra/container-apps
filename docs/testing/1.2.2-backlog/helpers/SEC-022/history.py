#!/usr/bin/env python3
"""A real interactive bash with history on, fed through a pseudo-terminal, giving a secret value to
``nca secret set`` in every way the help text of the command suggests ("Set a value read from stdin",
``--value-stdin``). After ``exit`` it reads the history file and counts the values in it.

    history.py WORKDIR MODE [CONTEXT_HOME]      MODE: remote (host CLI, context ``remote``) or local (m1 socket)

WORKDIR/needles holds the values (never printed). Prints one JSON object with the history lines
(every value blanked) and the number of occurrences of each value in the file.
Ways, per mode (label in brackets):
  1  redirect from a file                      nca secret set N --value-stdin < FILE                      [HL1/HR1]
  2  pipe from printf, the value typed in      printf '%s\\n' VALUE | nca secret set N --value-stdin      [HL2/HR2]
  3  typed on the terminal                     nca secret set N --value-stdin    (then the value, Ctrl-D)  [HL3/HR3]
  4  read silently, then pipe the variable     read -rs V; printf '%s\\n' "$V" | nca secret set N ...     [HL4/HR4]
  5  here-document                             nca secret set N --value-stdin <<EOF ... EOF     [HR5, remote only]
"""
import json
import os
import pty
import select
import sys
import time

work, mode = sys.argv[1], sys.argv[2]
home = sys.argv[3] if len(sys.argv) > 3 else os.environ["HOME"]
values = dict(line.split(" ", 1)[0:2] for line in open(os.path.join(work, "needles")).read().split("\n") if line)
values = {k: v.strip() for k, v in values.items()}
prefix = "HR" if mode == "remote" else "HL"
nca = (f'{os.environ["NCA_HOST_BIN"]} --context remote' if mode == "remote"
       else f'docker exec -i {os.environ["LIVE_PREFIX"]}-m1 nca')
hist = os.path.join(work, f"bash_history-{mode}")
valfile = os.path.join(work, f"valfile-{mode}")
for p in (hist, valfile):
    if os.path.exists(p):
        os.unlink(p)
old = os.umask(0o077)
open(valfile, "w").write(values[prefix + "1"] + "\n")
os.umask(old)

env = {"PATH": os.environ["PATH"], "HOME": home, "HISTFILE": hist, "HISTSIZE": "1000", "HISTFILESIZE": "1000",
       "TERM": "xterm", "PS1": "PROMPT> ", "LIVE_PREFIX": os.environ["LIVE_PREFIX"]}
pid, fd = pty.fork()
if pid == 0:
    os.execvpe("bash", ["bash", "--noprofile", "--norc", "-i"], env)

out = b""


def pump(until=None, timeout=20.0):
    """Read the terminal until the prompt (or `until`) appears at the end of the output."""
    global out
    end = time.time() + timeout
    mark = until or b"PROMPT> "
    start = len(out)
    while time.time() < end:
        r, _, _ = select.select([fd], [], [], 0.2)
        if r:
            try:
                data = os.read(fd, 65536)
            except OSError:
                return False
            if not data:
                return False
            out += data
        if out[start:].endswith(mark):
            return True
    return False


def send(text):
    os.write(fd, text.encode())


pump()
name = lambda n: f"sec022-h{mode[0]}{n}"
V = lambda n: values[f"{prefix}{n}"]
steps = [
    (f"{nca} secret set {name(1)} --value-stdin < {valfile}\n", None),
    (f"printf '%s\\n' {V(2)} | {nca} secret set {name(2)} --value-stdin\n", None),
    (f"{nca} secret set {name(3)} --value-stdin\n", V(3) + "\n\x04"),
    ("read -rs V\n", V(4) + "\n"),
    (f"printf '%s\\n' \"$V\" | {nca} secret set {name(4)} --value-stdin\n", None),
]
if mode == "remote":
    steps.append((f"{nca} secret set {name(5)} --value-stdin <<EOF\n{V(5)}\nEOF\n", None))
for line, extra in steps:
    send(line)
    if extra:
        time.sleep(0.8)
        send(extra)
    if not pump(timeout=20):
        print("no prompt after:", line.split()[0], file=sys.stderr)
send("exit\n")
time.sleep(0.8)
try:
    os.waitpid(pid, 0)
except ChildProcessError:
    pass

text = open(hist, errors="replace").read() if os.path.exists(hist) else ""
counts = {label: text.count(v) for label, v in values.items() if label.startswith(prefix)}
shown = text
for label, v in values.items():
    shown = shown.replace(v, f"<{label}>")
transcript = out.decode(errors="replace")
echoed = {label: transcript.count(v) for label, v in values.items() if label.startswith(prefix)}
print(json.dumps({"mode": mode, "history_file_lines": shown.splitlines(), "values_in_history_file": counts,
                  "values_echoed_on_terminal": echoed}, indent=1))
