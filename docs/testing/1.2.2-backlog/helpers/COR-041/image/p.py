"""Prints this process own argv and environment, byte for byte, then waits."""
import hashlib
import json
import sys
import time

argv = open("/proc/self/cmdline", "rb").read().split(b"\0")[:-1]
environ = open("/proc/self/environ", "rb").read().split(b"\0")[:-1]
env = {}
for entry in environ:
    name, _, value = entry.partition(b"=")
    env[name] = value


def text(raw):
    return raw.decode("utf-8", "surrogateescape")


print("ARGV " + json.dumps([text(a) for a in argv]), flush=True)
print("ENVNAMES " + json.dumps(sorted(text(n) for n in env)), flush=True)
for name in (b"IMG", b"B", b"C", b"D", b"HOME"):
    if name in env:
        value = env[name]
        print("ENVVAR %s %d %s %s" % (text(name), len(value), hashlib.sha256(value).hexdigest(),
                                      json.dumps(text(value))), flush=True)
    else:
        print("ENVVAR %s absent" % text(name), flush=True)
print("DONE", flush=True)
time.sleep(3600)
