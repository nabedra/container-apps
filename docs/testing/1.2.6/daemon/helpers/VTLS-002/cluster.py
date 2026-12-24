#!/usr/bin/env python3
"""The cluster of VTLS-002 behind scenario.py, and the steps of run.sh that need more than a line.

Machines are those of the 1.2.5 shared fixture (FIX_PREFIX, FIX_SUBNET, FIX_WORK, FIX_SHARED set by
run.sh), the authority and DNS those of the shared ACME fixture (ACME_GATE_IP).

  cluster.py leader | kill-leader M | start-daemon M | off M | on M | daemon-back M
  cluster.py configure DIRECTORY ROOT.pem     on every machine: resolver, trusted root, config.json, restart
  cluster.py deploy DOMAIN...                 the app with one HTTPS route for each domain
  cluster.py collect RUN_DIR KEYS_DIR         journals, events and API answers to RUN_DIR/logs;
                                              the ingress's files to KEYS_DIR (kept out of the results)
"""
import datetime, json, os, subprocess, sys, tempfile, time

PREFIX, SUBNET, WORK = os.environ["FIX_PREFIX"], os.environ["FIX_SUBNET"], os.environ["FIX_WORK"]
SHARED = os.environ["FIX_SHARED"]
MACHINES = ["m1", "m2", "m3"]


def ctr(m):
    return f"{PREFIX}-{m}"


def run(*args, timeout=120, check=True, stdin=None):
    done = subprocess.run(args, capture_output=True, text=True, timeout=timeout, input=stdin)
    if check and done.returncode:
        sys.exit(f"{args[:4]}: {done.stderr.strip()[-400:]}")
    return done.stdout


def mx(m, script, timeout=60, check=True, stdin=None):
    return run("docker", "exec", "-i", ctr(m), "sh", "-c", script, timeout=timeout, check=check, stdin=stdin)


def running(m):
    return run("docker", "inspect", "-f", "{{.State.Running}}", ctr(m), check=False).strip() == "true"


def point(m):
    # Docker writes a container's resolv.conf anew at every start of it.
    mx(m, f"printf 'nameserver {os.environ['ACME_GATE_IP']}\\n' >/etc/resolv.conf")


def leader():
    for m in MACHINES:
        if not running(m):
            continue
        try:
            status = json.loads(mx(m, "nca --json cluster status", timeout=8))
            listed = json.loads(mx(m, "nca --json machines", timeout=8))["items"]
        except (ValueError, SystemExit, subprocess.TimeoutExpired):
            continue
        for x in listed:
            if x["id"] == status.get("leader_id"):
                return "m%d" % (int(x["address"].rsplit(":", 1)[0].rsplit(".", 1)[1]) - 10)
    return ""


def kill_leader(m):
    # kill -9 of the daemon; the stop keeps systemd from starting it again before another leads.
    mx(m, 'p=$(systemctl show nca -P MainPID); [ "$p" != 0 ] && kill -9 "$p"; systemctl stop nca')


def daemon_back(m):
    end = time.time() + 120
    while time.time() < end:
        try:
            if mx(m, "systemctl is-active nca", timeout=8, check=False).strip() == "active":
                text = mx(m, "systemctl show nca -P ActiveEnterTimestamp --timestamp=us+utc").strip()
                when = datetime.datetime.strptime(text, "%a %Y-%m-%d %H:%M:%S.%f UTC")
                return when.replace(tzinfo=datetime.timezone.utc).timestamp()
        except subprocess.TimeoutExpired:
            pass
        time.sleep(0.2)
    sys.exit(f"the daemon of {m} did not come back")


def on(m):
    run("docker", "start", ctr(m))
    end = time.time() + 60
    while time.time() < end:
        try:
            point(m)
            return
        except SystemExit:
            time.sleep(0.2)


def configure(directory, root):
    for m in MACHINES:
        point(m)
        run("docker", "cp", root, f"{ctr(m)}:/etc/nca-acme-root.pem")
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "config.json")
            run("docker", "cp", f"{ctr(m)}:/etc/nca/config.json", path)
            with open(path) as f:
                config = json.load(f)
            config["acme_directory"] = directory
            config["extra_acme_roots"] = ["/etc/nca-acme-root.pem"]
            with open(path, "w") as f:
                json.dump(config, f)
            run("docker", "cp", path, f"{ctr(m)}:/etc/nca/config.json")
    for m in MACHINES:
        mx(m, "systemctl restart nca")
        daemon_back(m)


def deploy(domains):
    release = {"resources": [{"kind": "app", "spec": {
        "id": "web", "image": os.environ["NCA_FIXTURE_IMAGE"], "port": 8080,
        "command": ["httpd", "-f", "-p", "8080"], "routes": domains}}]}
    mx("m1", "cat >/tmp/release.json", stdin=json.dumps(release))
    print(mx("m1", "nca --json deploy -f /tmp/release.json --wait 3m", timeout=240)[-2000:])


def collect(out, keys):
    logs = os.path.join(out, "logs")
    os.makedirs(logs, exist_ok=True)
    os.makedirs(keys, mode=0o700, exist_ok=True)

    def keep(name, text):
        with open(os.path.join(logs, name), "w") as f:
            f.write(text)

    for m in MACHINES:
        if not running(m):
            run("docker", "start", ctr(m), check=False)
            time.sleep(20)
        keep(f"journal-{m}.txt", mx(m, "journalctl -o short-precise --no-pager -u 'nca*'", check=False))
        keep(f"journal-containers-{m}.txt", mx(
            m, "for c in $(docker ps -a --format '{{.Names}}'); do echo \"== $c\"; docker logs \"$c\" 2>&1; done",
            check=False))
        # DynamicUser=yes: /var/lib/nca-ingress is a link to here.
        run("docker", "cp", f"{ctr(m)}:/var/lib/private/nca-ingress/.", os.path.join(keys, m), check=False)
    # Every answer of the API that concerns certificates, errors included.
    sys.path.insert(0, SHARED)
    from clients import Direct
    api = Direct(os.path.join(WORK, "api_key"), [f"{SUBNET}.{10 + int(m[1:])}" for m in MACHINES])
    answers = []

    def ask(method, path):
        try:
            a = api.request(method, path)
        except OSError as e:
            a = {"status": None, "body": type(e).__name__}
        answers.append({"method": method, "path": path, "status": a["status"], "body": a["body"]})
        return a.get("json")

    listed = ask("GET", "/v3/certificates") or {}
    ids = [item["id"] for item in listed.get("items", []) if item.get("id")]
    for i in ids:
        ask("GET", f"/v3/certificates/{i}")
    for i in ids[:1]:
        ask("DELETE", f"/v3/certificates/{i}")  # an automatic one is refused: an error answer
    for path in ("/v3/apps/web", "/v3/apps/web/status", "/v3/cluster/status", "/v3/certificates/absent"):
        ask("GET", path)
    keep("api.txt", "".join(json.dumps(x) + "\n" for x in answers))
    keep("events.txt", "".join(json.dumps(x) + "\n" for x in api.events()))
    keep("api-cli.txt", mx("m1", "nca cert list; nca --json cert list; nca app status web", check=False))


if __name__ == "__main__":
    what, args = sys.argv[1], sys.argv[2:]
    if what == "leader":
        print(leader())
    elif what == "kill-leader":
        kill_leader(args[0])
    elif what == "start-daemon":
        mx(args[0], "systemctl start nca")
    elif what == "off":
        run("docker", "kill", ctr(args[0]))  # the plug is pulled
    elif what == "on":
        on(args[0])
    elif what == "daemon-back":
        print(daemon_back(args[0]))
    elif what == "configure":
        configure(args[0], args[1])
    elif what == "deploy":
        deploy(args)
    elif what == "collect":
        collect(args[0], args[1])
