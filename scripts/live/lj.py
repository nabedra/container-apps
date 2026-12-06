"""JSON helpers for run.sh. Reads the output of an `nca ... --json` command on stdin.

The plan fixes the API's shapes only loosely (lists are pages with `items`), so each helper
accepts the plausible forms: a bare list, `{"items": [...]}`, or an object with one list.

  lj.py get KEY [KEY...]        print the first present top-level key (string or JSON)
  lj.py machines-ready N        exit 0 when at least N machines are ready
  lj.py event TYPE SUBSTR       exit 0 when an event of TYPE whose JSON contains SUBSTR exists
  lj.py count                   print the number of items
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
        # Newline-delimited JSON (events).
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
    if isinstance(data, dict):
        for key in ("items", "machines", "events", "data"):
            if isinstance(data.get(key), list):
                return data[key]
        lists = [v for v in data.values() if isinstance(v, list)]
        if len(lists) == 1:
            return lists[0]
    return []


def ready(m):
    if not isinstance(m, dict):
        return False
    status = str(m.get("status", "")).lower()
    if status == "ready":
        return True
    state = str(m.get("state", "")).lower()
    return state == "active" and m.get("reachable") is True and m.get("joined", True) is not False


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
                if key in data and data[key] is not None:
                    v = data[key]
                    print(v if isinstance(v, str) else json.dumps(v))
                    return 0
        return 1
    if cmd == "machines-ready":
        n = sum(1 for m in items(data) if ready(m))
        print(n)
        return 0 if n >= int(args[0]) else 1
    if cmd == "event":
        want_type, needle = args[0], args[1]
        for e in items(data):
            if isinstance(e, dict) and e.get("type") == want_type and needle in json.dumps(e):
                return 0
        return 1
    if cmd == "count":
        print(len(items(data)))
        return 0
    print("unknown command " + cmd, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
