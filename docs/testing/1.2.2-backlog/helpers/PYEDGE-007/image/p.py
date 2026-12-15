"""Reads this process's own argv and environment (/proc/self), byte for byte, and prints them.

Lines (every value is JSON with ASCII escapes, so one value is one log line unless it is long):
  ARGV <json list>                       the argv after the script name
  ENV <name> <bytes> <sha256> <json>     one per variable named V.. (the corpus); a variable whose value is over 4096
                                         bytes prints "-" instead of the json
  BIG <name> <bytes> <sha256> <first 40 bytes json> <last 40 bytes json>   the same for names that start with E or N
  DONE
Then it waits, so that /proc/<pid>/environ can be read from outside as well.
"""
import hashlib
import json
import time

argv = open("/proc/self/cmdline", "rb").read().split(b"\0")[:-1]
environ = open("/proc/self/environ", "rb").read().split(b"\0")[:-1]


def text(raw):
    return raw.decode("utf-8", "surrogateescape")


print("ARGV " + json.dumps([text(a) for a in argv[2:]]), flush=True)
for entry in environ:
    name, _, value = entry.partition(b"=")
    digest = hashlib.sha256(value).hexdigest()
    if name.startswith(b"V"):
        shown = json.dumps(text(value)) if len(value) <= 4096 else "-"
        print("ENV %s %d %s %s" % (text(name), len(value), digest, shown), flush=True)
    elif name[:1] in (b"E", b"N"):
        print("BIG %s %d %s %s %s" % (text(name), len(value), digest, json.dumps(text(value[:40])),
                                      json.dumps(text(value[-40:]))), flush=True)
print("DONE", flush=True)
time.sleep(3600)
