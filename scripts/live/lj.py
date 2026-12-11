"""JSON helpers for run.sh. Reads the output of an `nca --json ...` command on stdin.

Lists are `{"items": [...], "next_page_token": null}` (admin API v2); streams (`app logs`,
`cron run logs`) are one JSON object per line.

  lj.py get KEY [KEY...]      print the first present top-level key (string or JSON)
  lj.py count                 print the number of items
  lj.py len KEY               print the length of the list or object under KEY
  lj.py path A.B.0.C          print the value at a dotted path (digits index lists); exit 1 if absent
  lj.py revision-with K=V     History: print the ID of the oldest revision whose pod_spec.env K is V
  lj.py machines-ready N      exit 0 when at least N machines have status "active"
  lj.py machines-up N         exit 0 when at least N machines are active or draining (joined and reachable)
  lj.py machine-id ADDRESS    print the ID of the machine whose address is ADDRESS (host:port)
  lj.py app-ready N           AppStatus: exit 0 when state "ready" with N desired and N ready pods
  lj.py app-stopped           AppStatus: exit 0 when stopped with no running pod
  lj.py not-on MACHINE_ID     Pods: exit 0 when no pod is on that machine
  lj.py log-has SUBSTR        Log lines: exit 0 when a message contains SUBSTR
"""

import json
import sys


def load():
    raw = sys.stdin.read().strip()
    if not raw:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        out = []
        for line in raw.splitlines():
            line = line.strip()
            if line:
                try:
                    out.append(json.loads(line))
                except ValueError:
                    pass
        return out


def items(data):
    if isinstance(data, list):
        return data
    if isinstance(data, dict) and isinstance(data.get("items"), list):
        return data["items"]
    return []


def main(argv):
    if len(argv) < 2:
        print(__doc__, file=sys.stderr)
        return 2
    cmd, args = argv[1], argv[2:]
    data = load()
    if cmd == "get":
        if isinstance(data, str):
            print(data)
            return 0
        if isinstance(data, dict):
            for key in args:
                if data.get(key) is not None:
                    v = data[key]
                    print(v if isinstance(v, str) else json.dumps(v))
                    return 0
        return 1
    if cmd == "count":
        print(len(items(data)))
        return 0
    if cmd == "path":
        # lj.py path a.b.c: the value at a dotted path (digits index lists); exit 1 when absent
        value = data
        for part in args[0].split("."):
            if isinstance(value, list) and part.isdigit() and int(part) < len(value):
                value = value[int(part)]
            elif isinstance(value, dict) and part in value:
                value = value[part]
            else:
                return 1
        print(value if isinstance(value, str) else json.dumps(value))
        return 0
    if cmd == "revision-with":
        # lj.py revision-with KEY=VALUE: the oldest history item whose spec.pod_spec.env KEY is VALUE
        key, _, want = args[0].partition("=")
        for item in reversed(items(data)):
            env = ((item.get("spec") or {}).get("pod_spec") or {}).get("env") or {}
            if env.get(key) == want:
                print(item.get("id"))
                return 0
        return 1
    if cmd == "len":
        value = data.get(args[0]) if isinstance(data, dict) else None
        print(len(value) if isinstance(value, (list, dict)) else 0)
        return 0
    if cmd == "machines-ready":
        n = sum(1 for m in items(data) if isinstance(m, dict) and m.get("status") == "active")
        print(n)
        return 0 if n >= int(args[0]) else 1
    if cmd == "machines-up":
        # N machines are joined and reachable: status "active" or "draining" (a drained machine stays
        # draining until it is removed, so "machines-ready" never counts it again).
        n = sum(1 for m in items(data) if isinstance(m, dict) and m.get("status") in ("active", "draining"))
        print(n)
        return 0 if n >= int(args[0]) else 1
    if cmd == "machine-id":
        for m in items(data):
            if isinstance(m, dict) and m.get("address") == args[0]:
                print(m.get("id"))
                return 0
        return 1
    if cmd == "app-ready":
        n = int(args[0])
        ok = (
            isinstance(data, dict)
            and data.get("state") == "ready"
            and data.get("desired_pods") == n
            and data.get("ready_pods") == n
        )
        return 0 if ok else 1
    if cmd == "app-stopped":
        ok = isinstance(data, dict) and data.get("stopped") is True and data.get("running_pods") == 0
        return 0 if ok else 1
    if cmd == "not-on":
        pods = items(data)
        on = [p for p in pods if isinstance(p, dict) and p.get("machine_id") == args[0]]
        return 0 if pods and not on else 1
    if cmd == "log-has":
        lines = data if isinstance(data, list) else [data]
        for line in lines:
            if isinstance(line, dict) and args[0] in str(line.get("message", "")):
                return 0
        return 1
    print("unknown command " + cmd, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
