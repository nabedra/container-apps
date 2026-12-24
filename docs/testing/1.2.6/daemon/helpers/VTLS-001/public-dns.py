"""The steps of public-dns.sh after the cluster is up. `public-dns.py OUT HERE SHELL_FUNCTIONS`.

Prints what was seen, with names and never an address; OUT/dns.txt has every DNS question the machine sent."""
import json, os, re, subprocess, sys, time

OUT, HERE, SHELL = sys.argv[1:4]
E = os.environ
M1, RESOLVER = E["FIX_PREFIX"] + "-m1", E["RESOLVER"]


def sh(*args, check=True, timeout=120):
    done = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    if check and done.returncode:
        raise RuntimeError("%s: %s" % (" ".join(args[:6]), done.stderr.strip()[-600:]))
    return done.stdout


def dig(*args):
    return [w.rstrip(".") for w in sh("docker", "exec", E["DIG"], "dig", "+short", "+time=3", "+tries=1", *args).split()]


def shell(command):
    sh("bash", "-c", SHELL + "\n" + command)


def nca(*args):
    return sh("docker", "exec", M1, "nca", "--json", *args, timeout=30)


def deploy(domain):
    sh("docker", "run", "--rm", "--network", E["FIX_PREFIX"] + "-net", "--user", "%d:%d" % (os.getuid(), os.getgid()),
       "-v", E["REPO"] + "/sdk/python:/sdk:ro", "-v", HERE + ":/check:ro", "-v", E["API_KEY_FILE"] + ":/key:ro",
       "-e", "PYTHONPATH=/sdk/src", "-e", "PYTHONDONTWRITEBYTECODE=1", E["CLIENT_IMAGE"], "python", "/check/deploy.py",
       "https://%s.11:7400" % E["FIX_SUBNET"], E["APP_IMAGE"], domain)


def until_reason(domain, start):
    """Each new (state, reason) of the route's certificate, until it says where the domain points. 120 s."""
    seen = None
    while time.time() - start < 120:
        certificates = json.loads(nca("app", "status", "web")).get("certificates") or []
        now = [(c.get("state"), c.get("reason")) for c in certificates if domain in c.get("route", "")]
        if now and now[0] != seen:
            seen = now[0]
            yield time.time() - start, seen[0], seen[1]
            if seen[1] and "points at" in seen[1]:
                return
        time.sleep(0.5)


# Who is at which address, for names instead of addresses. Asked of the resolver only.
names = {RESOLVER: "the resolver"}
zone_servers = {}
for zone in ("com", "org", "example.com", "example.org"):
    zone_servers[zone] = sorted(dig("@" + RESOLVER, zone, "NS"))
    for server in zone_servers[zone]:
        for kind in ("A", "AAAA"):
            for address in dig("@" + RESOLVER, server, kind):
                names.setdefault(address, "a server of %s (%s)" % (zone, server))
for zone in ("example.com", "example.org"):
    print("name servers of %s: %s" % (zone, ", ".join(zone_servers[zone])))

sh("docker", "exec", "-d", M1, "tcpdump", "-i", "any", "-nn", "-U", "-w", "/tmp/dns.pcap", "port", "53")
time.sleep(2)

marks = {}


def step(domain, step_name):
    marks[step_name] = time.time()
    deploy(domain)
    start = marks[step_name]
    reason = None
    for after, state, text in until_reason(domain, start):
        address = re.search(r"points at ([0-9a-f.:]+),", text or "")
        if address:
            reason = address.group(1)
        shown = re.sub(r"\b(\d{1,3}\.){3}\d{1,3}\b|\b([0-9a-f]{1,4}:){2,}[0-9a-f:]*", "<an address>", text or "")
        print("%s: +%.1fs %s: %s" % (step_name, after, state, shown))
    return reason


try:
    # Step 2: example.com, the resolver open.
    address = step("example.com", "step 2")
    server = zone_servers["example.com"][0]
    given = dig("@" + server, "example.com", "A") + dig("@" + server, "example.com", "AAAA")
    print("step 2: the address in the status is one of the %d that dig @%s gives for example.com: %s"
          % (len(given), server, address in given))
    nca("app", "remove", "web")
    print("step 2: the app is removed")
    time.sleep(3)

    # Step 4: port 53 only to the resolver; a second domain, whose zone nothing has asked about.
    shell("block -I")
    try:
        address = step("www.example.org", "step 4")
        given = dig("@" + RESOLVER, "www.example.org", "A") + dig("@" + RESOLVER, "www.example.org", "AAAA")
        print("step 4: the address in the status is one of the %d the resolver gives for www.example.org: %s"
              % (len(given), address in given))
        nca("app", "remove", "web")
        print("step 4: the app is removed")
        counters = sh("bash", "-c", SHELL + "\nhost_iptables -nvxL DOCKER-USER")
        dropped = [int(line.split()[0]) for line in counters.splitlines() if " DROP " in line]
        print("step 4: packets to port 53 dropped on the way (udp, tcp): %s" % dropped)
    finally:
        shell("block -D")
finally:
    sh("docker", "exec", M1, "pkill", "-INT", "tcpdump", check=False)
    time.sleep(1)
    text = sh("docker", "exec", M1, "tcpdump", "-nn", "-tt", "-r", "/tmp/dns.pcap", check=False)

    # Every question the machine sent, and when its answer came.
    line_of = re.compile(r"^(\d+\.\d+) \S+\s+(Out|In)\s+IP6? (\S+) > (\S+): (\d+)\S* (.*)$")
    questions, waiting = [], {}
    for line in text.splitlines():
        m = line_of.match(line)
        if not m:
            continue
        at, way, source, target, number, rest = m.groups()
        at = float(at)
        if way == "Out" and target.rsplit(".", 1)[1] == "53":
            q = re.search(r"([A-Z]+[0-9]*)\? (\S+?)\.? \(", rest)
            if q:
                server = names.get(target.rsplit(".", 1)[0], "another address")
                entry = {"at": at, "kind": q.group(1), "name": q.group(2).lower(), "to": server, "answered": None}
                questions.append(entry)
                waiting[(target, source, number)] = entry
        elif way == "In" and (source, target, number) in waiting:
            entry = waiting.pop((source, target, number))
            entry["answered"] = at - entry["at"]

    with open(os.path.join(OUT, "dns.txt"), "w") as f:
        for q in questions:
            step_of = "step 4" if "step 4" in marks and q["at"] >= marks["step 4"] else "step 2"
            f.write("%s +%7.3fs %-4s %-28s -> %s: %s\n" % (
                step_of, q["at"] - marks.get(step_of, q["at"]), q["kind"], q["name"], q["to"],
                "no answer" if q["answered"] is None else "answered in %d ms" % (q["answered"] * 1000)))

    own = [q for q in questions if q["name"] == "example.com" and q["to"].startswith("a server of example.com")]
    print("step 3: %d DNS questions captured; %d about example.com went to the zone's own servers (%d answered)"
          % (len(questions), len(own), sum(q["answered"] is not None for q in own)))
    if "step 4" in marks:
        four = [q for q in questions if q["at"] >= marks["step 4"] and q["name"] in ("example.org", "www.example.org")]
        direct = [q for q in four if q["name"] == "www.example.org" and q["to"].startswith("a server of example.org")]
        back = [q for q in four if q["name"] == "www.example.org" and q["to"] == "the resolver" and q["kind"] == "A"]
        print("step 4: %d questions about www.example.org to the zone's own servers, %d answered"
              % (len(direct), sum(q["answered"] is not None for q in direct)))
        if four and back:
            first = four[0]["at"]
            print("step 4: the first look began with %s %s; the resolver was asked for www.example.org after %.1fs%s"
                  % (four[0]["kind"], four[0]["name"], back[0]["at"] - first,
                     "" if back[0]["answered"] is None
                     else " and had answered after %.1fs" % (back[0]["at"] - first + back[0]["answered"])))
        else:
            print("step 4: no fallback question to the resolver was captured")
