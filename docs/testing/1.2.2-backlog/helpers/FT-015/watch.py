#!/usr/bin/env python3
"""Watchers for FT-015, run on the WSL host against the machine containers of a ``live`` cluster.

  sampler   per machine, once per second (a loop of ``docker ps -aq`` and one ``docker inspect`` of everything,
            then ``sleep 1``): container id, StartedAt, RestartCount, state, name, label nca.op, label nca.alloc.
            Every sample starts with a line ``T <epoch>``. Written gzipped to samples-<machine>.txt.gz.
  events    ``docker events`` of the machine's own Docker for the whole run, one JSON object per line, gzipped.
  probes    an HTTP GET into every pod of the machine every second, from the machine itself (bash /dev/tcp),
            one line ``<epoch> <ip> <status line | FAIL>``. Started once per phase with the pods that exist then.

Docker of the machine runs inside the machine container, so ``docker exec`` reaches it whatever happens to the
daemon (stopped) or the machine's network (cut): these watchers use neither.
"""
import gzip  # noqa: F401  (documentation: files are gzip streams)
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402

SAMPLER = r"""
while :; do
  echo "T $(date +%s.%N)"
  ids=$(docker ps -aq --no-trunc 2>&1)
  if [ -n "$ids" ]; then
    docker inspect --format '{{.Id}} {{.State.StartedAt}} {{.RestartCount}} {{.State.Status}} {{.Name}} op={{index .Config.Labels "nca.op"}} alloc={{index .Config.Labels "nca.alloc"}}' $ids 2>&1
  fi
  sleep 1
done
"""

PROBER = r"""
while :; do
  t=$(date +%s.%N)
  for ip in "$@"; do
    l=""
    if { printf 'GET /hostname HTTP/1.0\r\n\r\n' >&3; read -t 1 -r l <&3 || true; } 2>/dev/null 3<>/dev/tcp/$ip/8080; then
      echo "$t $ip ${l%$'\r'}"
    else
      echo "$t $ip FAIL"
    fi
  done
  sleep 1
done
"""


def _start(machine, argv, path, stdin_text=None):
    out = open(path, "wb")
    gz = subprocess.Popen(["gzip", "-c"], stdin=subprocess.PIPE, stdout=out)
    p = subprocess.Popen(["docker", "exec", "-i", live.container(machine)] + argv, stdin=subprocess.DEVNULL,
                         stdout=gz.stdin, stderr=subprocess.DEVNULL)
    return {"machine": machine, "proc": p, "gzip": gz, "file": out, "path": path}


def install_scripts(machines):
    for m in machines:
        for name, body in (("ft015-sampler.sh", SAMPLER), ("ft015-prober.sh", PROBER)):
            live.mx(m, "sh", "-c", f"cat > /tmp/{name}", input=body)


def start_sampler(machine, outdir):
    return _start(machine, ["sh", "/tmp/ft015-sampler.sh"], os.path.join(outdir, f"samples-{machine}.txt.gz"))


def start_events(machine, outdir):
    return _start(machine, ["docker", "events", "--format", "{{json .}}"], os.path.join(outdir, f"events-{machine}.jsonl.gz"))


def start_prober(machine, ips, outdir, tag):
    return _start(machine, ["bash", "/tmp/ft015-prober.sh"] + list(ips), os.path.join(outdir, f"probes-{tag}-{machine}.txt.gz"))


def stop(handle, pattern):
    """End a watcher: kill the process inside the machine, then the docker exec client, then close the gzip."""
    live.mx(handle["machine"], "pkill", "-f", pattern, check=False)
    p = handle["proc"]
    try:
        p.wait(timeout=5)
    except subprocess.TimeoutExpired:
        p.terminate()
        p.wait()
    handle["gzip"].stdin.close()
    handle["gzip"].wait()
    handle["file"].close()
