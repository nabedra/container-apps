"""VSTEP-003: a new version is tried in production before any visitor sees it.

    python3 check.py NCA OUT                      the whole record, about 5 minutes
    python3 check.py NCA_CONTROL OUT --control    the negative control: the same check up to sentence (1), with a build that
                                                  reads 0% as 1% (control.diff). (1) has to fail. About 2 minutes
    python3 check.py NCA OUT --try                all of it with short times and no wait for a quiet laptop: no verdict

OUT is a new directory, and OUT/evidence is what the evidence keeps, with TOKEN1 to TOKEN4 for the tokens. Exit 0: every
sentence holds, or in the control (1) does not. 1: a sentence does not hold. 3: the laptop was too slow for a verdict.

One app has visitors from its first version to the end. Version 1 is image 1 and blue, version 2 image 2 and green,
version 3 image 3, red, and answers 500 to everything. All are declared as blue-green.

  rollout 1   version 2. Nobody gets it (1), the link (2), everybody gets it (4), back while version 1 is kept (5)
  rollout 2   version 2 again, to everybody, until version 1 is gone. So a rollout has also ended without a way back (7)
  rollout 3   version 3 with its link (3), then back
  rollout 4   version 1 as the new one, with NCA_LOG=trace on every machine and without visitors (7)

(5) wants that 1 s after the return of the command to go back "no container was started for it". The plan has the pods
replaced through the 10-second trial after every way back, so new containers start within that second. It is read as:
the way back needs no new container. `way_back` judges that by the times of the starts and by the containers that
answered, and also writes down the result by the letter.

Who says what, so that the product does not grade itself:
  the visitors (load.py)    which version each request got, and when it began
  curl with a cookie jar    what a browser with the link gets. Each request is a process of its own
  the pods and Docker       when each pod was ready, which requests reached it, and when each container started
  the API                   the link, and that a rollout stays or is over
"""
import argparse
import collections
import json
import secrets
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "shared"))
from harness import Cluster, run, say, timed, until  # noqa: E402
from nabedra_container_apps import Rollout  # noqa: E402
from visits import good  # noqa: E402

APP, HOST, PODS, RATE, VISITORS = "web", "web.test", 4, 200, 2000
ENV = {"1": {"COLOR": "blue"}, "2": {"COLOR": "green", "LOG": "1"}, "3": {"COLOR": "red", "FAIL": "500"}}
INGRESS = ("m1", "m2")

parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
parser.add_argument("nca")
parser.add_argument("out", type=Path)
parser.add_argument("--control", action="store_true")
parser.add_argument("--try", action="store_true", dest="short")
parser.add_argument("--name", default="v003", help="of the cluster")
options = parser.parse_args()
NOBODY, KEEP, STAYS = (15, 20, 10) if options.short else (60, 60, 30)  # seconds

results, asked, commands, tokens, marks = [], [], [], [], {}


def expect(sentence, what, value, wanted, ok):
    results.append({"sentence": sentence, "what": what, "value": value, "wanted": wanted, "ok": bool(ok)})
    say(f"  {'ok ' if ok else 'BAD'} ({sentence}) {what}: {value} (wanted {wanted})")


def note(sentence, what, value):
    """Something the record sets no limit for."""
    results.append({"sentence": sentence, "what": what, "value": value, "wanted": None, "ok": True})
    say(f"      ({sentence}) {what}: {value}")


def hidden(text):
    for number, token in enumerate(tokens, 1):
        text = text.replace(token, f"TOKEN{number}").replace(token[:-1], f"CUT{number}")
    return text


# ── a browser ──


class Browser:
    """curl with a cookie jar of its own, which decides what is kept and sent, as a browser's does."""

    count = 0

    def __init__(self):
        Browser.count += 1
        self.jar = options.out / "jars" / str(Browser.count)
        self.jar.parent.mkdir(exist_ok=True)

    def ask(self, what, machine, url, cookie=None, post=False):
        """One request to one ingress machine. `cookie`: that one and no jar."""
        command = ["curl", "-sS", "-i", "--max-time", "10", "--noproxy", "*", "--resolve",
                   f"{HOST}:80:{cluster.ip(machine)}", "-w", "\n%{redirect_url}"]
        command += ["-b", cookie] if cookie is not None else ["-b", self.jar, "-c", self.jar]
        began = time.time()
        result = run(*command, *(["-d", "x"] if post else []), url)
        head, _, rest = result.stdout.replace("\r\n", "\n").partition("\n\n")
        body, _, target = rest.rpartition("\n")
        lines = head.split("\n")
        fields = collections.defaultdict(list)
        for line in lines[1:]:
            name, _, value = line.partition(":")
            fields[name.strip().lower()].append(value.strip())
        first = lines[0].split(" ")
        row = {"what": what, "began": began, "ended": time.time(), "ingress": machine, "method": "POST" if post else "GET",
               "url": url, "status": int(first[1]) if len(first) > 1 else 0,
               **{name: (fields.get(f"x-{name}") or [None])[0] for name in ("version", "image", "color", "pod")},
               "redirect": target or None, "set": " && ".join(fields["set-cookie"]) or None, "body": body,
               "error": result.stderr.strip() or None}
        asked.append(row)
        return row


def told(rows):
    """What the requests got, counted: {"200 from version 1": 20}."""
    return dict(collections.Counter(f"{r['status']} from version {r['version']}" for r in rows))


def every(rows, status, version):
    return bool(rows) and all((r["status"], r["version"], r["image"]) == (status, version, version) for r in rows)


def link_of(limit=20):
    """The link in the status of the rollout, whose token is remembered."""
    link = until("a link in the status", limit, lambda: rollout().get("preview"))
    token = dict(parse_qsl(urlsplit(link).query))["nca-preview"]
    tokens.append(token)
    return link, token


def open_link(sentence, link, token, machine, path="/", others=()):
    """Opens the link in a new browser and wants a redirect to the same address without the token."""
    browser = Browser()
    plain = link.split("?")[0].rstrip("/") + path
    url = plain + "?" + "&".join([*others[:1], f"nca-preview={token}", *others[1:]])
    wanted = plain + ("?" + "&".join(others) if others else "")
    row = browser.ask("opens the link", machine, url)
    expect(sentence, f"the link {hidden(url)} on {machine}", [row["status"], hidden(row["redirect"] or "")], [303, wanted],
           300 <= row["status"] < 400 and row["redirect"] == wanted)
    return browser, row


def without_effect(what, number, version):
    """(7) The link and the cookie of a rollout that is over: what anybody gets, and nothing to keep."""
    token, rows = tokens[number - 1], []
    for turn in range(10):
        machine = INGRESS[turn % 2]
        rows.append(Browser().ask(f"old link, {what}", machine, f"http://{HOST}/?nca-preview={token}"))
        rows.append(Browser().ask(f"old cookie, {what}", machine, f"http://{HOST}/", cookie=f"nca-preview={token}"))
    kept = [r for r in rows if r["set"] or r["redirect"]]
    expect("7", f"20 requests with the link and the cookie of rollout {number}, {what}: answers, and those that redirect "
           "or set a cookie", [told(rows), len(kept)], [{f"200 from version {version}": 20}, 0],
           every(rows, 200, version) and not kept)


# ── the app ──


def rollout():
    return cluster.status(APP).get("rollout") or {}


def deploy(version):
    marks[f"deploy {version}, {len(tokens) + 1}"] = time.time()
    return cluster.deploy(APP, image=version, env=ENV[version], host=HOST, scale=PODS,
                          rollout=Rollout.blue_green(keep=f"{KEEP}s"))


def new_pods(version, since):
    """When each new pod of the version passed its ready check, by its own log, once all of them have."""
    def ready():
        times = [x["t"] for x in cluster.pods_log.find(e="ready", image=version) if x["t"] > since]
        return times if len(times) >= PODS else None
    times = until(f"{PODS} ready pods of version {version}", 60, ready)
    if not times or not until("the rollout waits at 0%", 30, lambda: (
            rollout().get("state"), rollout().get("share"), rollout()["new"]["ready_pods"]) == ("waiting", 0, PODS)):
        raise RuntimeError(f"version {version} did not get ready: {cluster.status(APP)}")
    return sorted(times)


def command(action):
    """`nca app promote web` or `rollback`, as a person types it on m1: when it was sent, when it had returned by the
    clock of the shell that ran it, and what it said."""
    sent = time.time()
    script = f"nca app {action} {APP} --json; code=$?; date +%s.%N >&2; exit $code"
    answer = cluster.on("m1", "sh", "-c", script)
    if answer.returncode:
        raise RuntimeError(f"{action} was refused: {answer.stderr}")
    returned = float(answer.stderr.split()[-1])
    marks[f"{action}, {len(tokens)}"] = sent
    commands.append({"what": f"nca app {action} {APP}", "sent": sent, "took": round(returned - sent, 3)})
    say(f"  {action} returned after {returned - sent:.2f} s")
    return sent, returned, json.loads(answer.stdout)


def over(version, limit=90):
    """No rollout in the status any more, and only pods of one version."""
    def alone():
        return not rollout() and [c["image"] for c in cluster.containers(APP)] == [version] * PODS
    if not until(f"the rollout is over with version {version} alone", limit, alone, 0.5):
        raise RuntimeError(f"it is not over: {cluster.status(APP)}")
    marks[f"over, {len(tokens)}"] = time.time()


class Watch(threading.Thread):
    """What the status says, four times a second."""

    def __init__(self):
        super().__init__(daemon=True)
        self.rows, self.open = [], True
        self.start()

    def run(self):
        while self.open:
            at = time.time()
            try:
                self.rows.append((at, cluster.status(APP)))
            except (RuntimeError, OSError) as error:
                self.rows.append((at, {"state": repr(error)[:200]}))
            time.sleep(max(0, at + 0.25 - time.time()))

    def between(self, start, end):
        return [status.get("rollout") or {} for at, status in self.rows if start <= at < end]

    def table(self, start):
        """One line for each change."""
        lines, before = ["second\tshare\tstate\tnext\tnew_ready\told_ready\tapp\tmessage"], None
        for at, status in self.rows:
            r = status.get("rollout") or {}
            sides = [f"{r[s]['ready_pods']}/{r[s]['pods']}" if r else "-" for s in ("new", "old")]
            row = [*(str(r.get(k, "-")) for k in ("share", "state", "next")), *sides, str(status.get("state")),
                   str(status.get("message") or "-")]
            if row != before:
                lines.append("\t".join([f"{at - start:.1f}", *row]))
            before = row
        return "\n".join(lines) + "\n"


# ── the sentences ──


def nobody(load):
    """(1) Rollout 1 runs with all its pods, and no visitor gets it. The same for the control."""
    deployed = time.time()
    deploy("2")
    ready = new_pods("2", deployed)
    time.sleep(max(0, ready[-1] + NOBODY + 0.5 - time.time()))
    end = ready[-1] + NOBODY
    time.sleep(1.5)  # what was asked by then is answered
    visits = load.visits()
    during = visits.between(ready[-1], end)
    note("1", "the 4 new pods were ready after (s)", [round(t - deployed, 2) for t in ready])
    expect("1", f"ready new pods, and pods of the version before, after {NOBODY} s",
           [rollout()["new"]["ready_pods"], rollout()["old"]["ready_pods"]], [PODS, PODS],
           [rollout()["new"]["ready_pods"], rollout()["old"]["ready_pods"]] == [PODS, PODS])
    got = during.versions()
    expect("1", f"answers by version in the {NOBODY} s after the 4th was ready, {len(during)} requests of "
           f"{len(during.visitors())} visitors", dict(got), "only 1", set(got) == {"1"} and len(during) >= RATE * NOBODY * 0.98)
    early = visits.between(deployed, ready[-1]).versions()
    expect("1", "answers by version before that, from the deploy on", dict(early), "only 1", set(early) == {"1"})
    reached = [x for x in cluster.pods_log.find(e="request", image="2") if deployed < x["t"] < end]
    expect("1", "requests that reached a new pod by the pods' own logs, also one that was answered by the other version",
           len(reached), 0, not reached)
    return visits


def the_link():
    """(2) The link of rollout 1, what its browser gets, and what a wrong token gets."""
    link, token = link_of()
    note("2", "the link in the status", hidden(link))
    note("2", "characters of the token, all hexadecimal", [len(token), all(c in "0123456789abcdef" for c in token)])
    browser, row = open_link("2", link, token, "m1")
    note("2", "the cookie that it sets", hidden(row["set"] or ""))
    rows = [browser.ask("browser with the link", "m1", row["redirect"] or f"http://{HOST}/")]
    for turn in range(1, 100):  # other addresses and methods too, as a person who tries a version makes them
        rows.append(browser.ask("browser with the link", INGRESS[turn % 2],
                                f"http://{HOST}/" + ("shop/cart?page=2" if turn % 4 == 3 else ""), post=turn % 10 == 5))
    by = collections.Counter(r["ingress"] for r in rows)
    expect("2", f"the browser's next 100 requests, {dict(by)}, {sum(r['method'] == 'POST' for r in rows)} of them POST",
           told(rows), {"200 from version 2": 100}, len(rows) == 100 and every(rows, 200, "2"))
    note("2", "new pods that answered them", len({r["pod"] for r in rows}))
    for machine in INGRESS:
        other, _ = open_link("2", link, token, machine, "/shop/cart", ("a=1", "b=2"))
        there = [other.ask("browser with the link", m, f"http://{HOST}/shop/cart?a=1&b=2") for m in INGRESS]
        expect("2", f"that browser on both ingress machines, after the link on {machine}", told(there),
               {"200 from version 2": 2}, every(there, 200, "2"))
    direct = [Browser().ask("curl -b", m, f"http://{HOST}/", cookie=f"nca-preview={token}") for m in INGRESS * 5]
    note("2", "`curl -b nca-preview=TOKEN`, without having opened the link", told(direct))

    wrong = {"another token": secrets.token_hex(16), "the last character changed": token[:-1] + ("0" if token[-1] != "0" else "1"),
             "the last character missing": token[:-1], "one more character": token + "0", "nothing": ""}
    for name, value in wrong.items():
        rows = []
        for turn in range(10):
            rows.append(Browser().ask(f"wrong cookie: {name}", INGRESS[turn % 2], f"http://{HOST}/", cookie=f"nca-preview={value}"))
            rows.append(Browser().ask(f"wrong link: {name}", INGRESS[turn % 2], f"http://{HOST}/?nca-preview={value}"))
        kept = [r for r in rows if r["set"] or r["redirect"]]
        expect("2", f"20 requests with a wrong token ({name}), half as a link and half as a cookie: answers, and those "
               "that redirect or set a cookie", [told(rows), len(kept)], [{"200 from version 1": 20}, 0],
               every(rows, 200, "1") and not kept)


def broken(seen):
    """(3) Rollout 3: a version that answers 500 to everything, and a rollout that this does not end."""
    deployment = deploy("3")
    new_pods("3", deployment["at"])
    link, token = link_of()
    without_effect("while rollout 3 is at 0%", 2, "2")
    browser, _ = open_link("3", link, token, "m1")
    began = time.time()
    rows = [browser.ask("browser with the link", INGRESS[turn % 2], f"http://{HOST}/") for turn in range(20)]
    expect("3", f"20 requests with the link, {dict(collections.Counter(r['ingress'] for r in rows))}", told(rows),
           {"500 from version 3": 20}, len(rows) == 20 and every(rows, 500, "3"))
    own = sum(r["body"].startswith("version=3 image=3 color=red pod=") for r in rows)
    expect("3", "of them with the app's own body", own, 20, own == 20)
    time.sleep(max(0, rows[-1]["ended"] + STAYS - time.time()))
    end = time.time()
    said = watch.between(began, end)
    states = sorted({(r.get("state"), r.get("share"), r["new"]["ready_pods"] if r else None) for r in said}, key=str)
    expect("3", f"what {len(said)} reads of the status said of the rollout until {STAYS} s after them: state, share, ready "
           "new pods", states, [("waiting", 0, PODS)], states == [("waiting", 0, PODS)])
    state = cluster.get(f"/v3/deployments/{deployment['id']}")["state"]
    expect("3", "its deployment then", state, "rolling_out", state == "rolling_out")
    moves = [e["data"] for e in cluster.events(seen, app=APP, kind="app.rollout") if e["timestamp"] / 1000 > began]
    expect("3", "changes of the share meanwhile", moves, [], not moves)
    note("3", "requests and errors that the status counts for version 3", [said[-1]["new"][k] for k in ("requests", "errors")]
         if said and said[-1] else None)


def way_back(visits, lines, sent, returned, end, old):
    """(5) Whether going back needed a new container: `lines` of the pods and of Docker, `old` the IDs of the containers
    that version 1 had before the rollout. All times are given in seconds after the return of the command."""
    def after(t):
        return round(t - returned, 3) if t is not None else None

    starts = {x["container"]: x["t"] for x in lines if x.get("by") == "docker" and x["e"] == "start"
              and x["alloc"].startswith(f"{APP}/") and sent < x["t"] < end}
    container = {x["pod"]: x["container"] for x in lines if "pod" in x}
    ready = sorted(x["t"] for x in lines if x["e"] == "ready" and x["container"] in starts)
    first = min(starts.values(), default=None)
    last = max((v.end for v in visits.between(sent - 5, end) if v.version == "2"), default=None)
    expect("5", "the last answer of version 2, and the first start of a new container (s after the return)",
           [after(last), after(first)], "the answer is before the start", last is not None and (first is None or last < first))

    # Until a new container is ready, whichever is the first: they start together, and not in the order of their checks.
    until_ready = ready[0] if ready else end
    for what, start, needed in (("from 1 s after the return", returned + 1, False),
                                ("from the last answer of version 2", last or sent, True)):
        there = visits.between(start, until_ready)
        by = collections.Counter(container.get(v.pod) for v in there)
        others = sum(n for c, n in by.items() if c not in old)
        expect("5", f"answers {what} on until the first new container was ready, {after(until_ready)} s after the return: "
               "requests, of the containers from before the rollout, of others", [len(there), len(there) - others, others],
               "none of others", not others and (len(there) or not needed) and len(old) == PODS)
        note("5", "the containers from before the rollout that gave them", len(set(by) & old))
    early = sorted(after(t) for t in starts.values() if t <= returned + 1)
    note("5", "BY THE LETTER: containers that started for it until 1 s after the return, where the record says none (s after "
         "the return)", early)
    note("5", "all containers that the way back started, and when they were ready (s after the return)",
         [sorted(after(t) for t in starts.values()), [after(t) for t in ready]])


def judge(visits, forth, back, before, second):
    """(4) and (5) by the visitors, once they are gone."""
    for name, (sent, returned, _), end in (("rollout 1", forth, back[0]), ("rollout 2", second[0], second[1])):
        there = visits.between(returned + 1, end)
        wrong = [v for v in there if (v.version, v.image, v.color) != ("2", "2", "green")]
        expect("4", f"{name}: answers of another version than 2 among the {len(there)} requests from 1 s after the return on, "
               f"for {end - returned - 1:.0f} s, {len(there.where(ingress='m1'))} at m1", len(wrong), 0, there and not wrong)
        last = max((v.begin for v in visits.between(sent, end) if v.version != "2"), default=sent)
        note("4", f"{name}: the last request that version 2 did not answer began after the return (s)", round(last - returned, 3))

    sent, returned, _ = back
    there = visits.between(returned + 1, marks["deploy 2, 2"])
    wrong = [v for v in there if (v.version, v.image, v.color) != ("1", "1", "blue")]
    expect("5", f"answers of another version than 1 among the {len(there)} requests from 1 s after the return on, for "
           f"{marks['deploy 2, 2'] - returned - 1:.0f} s, {len(there.where(ingress='m1'))} at m1", len(wrong), 0,
           there and not wrong)
    last = max((v.begin for v in visits.between(sent, marks["deploy 2, 2"]) if v.version != "1"), default=sent)
    note("5", "the last request that version 1 did not answer began after the return (s)", round(last - returned, 3))
    way_back(visits, cluster.pods_log.find(), sent, returned, marks["deploy 2, 2"], before[0])
    note("5", "containers of version 1 when the command was sent, of those from before the rollout",
         [len(before[1]), len(before[1] & before[0])])


def in_the_logs(what):
    """(7) What the machines' journals and log files have of the tokens. Afterwards a line with a token is written, so that
    a search that finds nothing has shown that it can find something."""
    parts = [t[:12] for t in tokens]  # also a token that was cut off
    script = ("journalctl --no-pager -o cat --all | grep -c -F {} ; journalctl --no-pager -o cat --all | wc -l; "
              "journalctl -u nca --no-pager -o cat | wc -l; journalctl -u 'nca-ingress*' --no-pager -o cat | wc -l; "
              "grep -r -l -a -F {} /var/log --exclude-dir=journal | wc -l; journalctl --no-pager | grep -c -i 'suppressed'").replace(
                  "{}", " ".join(f"-e {p}" for p in parts))
    said = cluster.each(lambda m: [int(n) for n in cluster.on(m, "sh", "-c", script).stdout.split()])
    expect("7", f"{what}: lines of the journal with a token, and files in /var/log, on each machine",
           {m: [n[0], n[4]] for m, n in said.items()}, "0 and 0", all(n[0] == n[4] == 0 for n in said.values()))
    note("7", f"{what}: lines that were searched on each machine: all, of nca, of nca-ingress, and those that say that "
         "journald dropped some", {m: [n[1], n[2], n[3], n[5]] for m, n in said.items()})
    expect("7", f"{what}: every machine has lines of nca, and m1 and m2 of nca-ingress", [
        all(n[2] for n in said.values()), all(said[m][3] for m in INGRESS)], [True, True],
        all(n[2] for n in said.values()) and all(said[m][3] for m in INGRESS))


def can_be_found():
    for m in cluster.machines:
        cluster.on(m, "logger", "-t", "vstep003", f"a line with {tokens[0]}")
    time.sleep(0.5)
    found = cluster.each(lambda m: int(cluster.on(m, "sh", "-c", f"journalctl --no-pager -o cat --all | grep -c -F {tokens[0][:12]}")
                                       .stdout or 0))
    expect("7", "the same search after one line with a token was written into each journal", found, "1 each",
           set(found.values()) == {1})


def talkative():
    """(7) Rollout 4, while every daemon and ingress process writes all it can."""
    script = ("for u in nca nca-ingress@; do mkdir -p /etc/systemd/system/$u.service.d; "
              "printf '[Service]\\nEnvironment=NCA_LOG=trace\\n' >/etc/systemd/system/$u.service.d/log.conf; done; "
              "systemctl daemon-reload; systemctl restart nca; "
              "if systemctl is-enabled -q nca-ingress; then systemctl restart nca-ingress; fi")
    for m in cluster.machines:
        result = cluster.on(m, "sh", "-ec", script)
        if result.returncode:
            raise RuntimeError(f"{m}: {result.stderr}")
        if not until(f"{m} is back", 60, lambda: cluster.on(m, "nca", "status").returncode == 0, 0.5):
            raise RuntimeError(f"{m} did not come back")
    time.sleep(3)
    script = ("for u in nca $(systemctl list-units --plain --no-legend 'nca-ingress@*' | cut -d' ' -f1); do "
              "tr '\\0' '\\n' </proc/$(systemctl show -P MainPID $u)/environ | grep -c -x NCA_LOG=trace; done")
    loud = {m: cluster.on(m, "sh", "-c", script).stdout.split() for m in cluster.machines}
    expect("7", "with NCA_LOG=trace: processes of nca and of nca-ingress that have it, on each machine", loud,
           "all, and on m1 and m2 also nca-ingress", all(set(n) == {"1"} for n in loud.values())
           and all(len(loud[m]) >= 2 for m in INGRESS))
    new_pods("1", deploy("1")["at"])
    link, token = link_of()
    for machine in INGRESS:
        browser, _ = open_link("7", link, token, machine)
        rows = [browser.ask("browser with the link", m, f"http://{HOST}/") for m in INGRESS * 3]
        expect("7", f"with NCA_LOG=trace: the browser with the link from {machine}", told(rows), {"200 from version 1": 6},
               every(rows, 200, "1"))
    command("promote")
    time.sleep(3)
    command("rollback")
    time.sleep(10)
    in_the_logs("with NCA_LOG=trace")
    script = "grep -r -l -a -F " + " ".join(f"-e {t}" for t in tokens) + " /var/lib/nca /run /etc 2>/dev/null; true"
    note("7", "files that are no logs and have a token: what the cluster stores",
         {m: sorted(set(cluster.on(m, "sh", "-c", script).stdout.split())) for m in cluster.machines})


def keep(visits, load, forth, back, second):
    """What the evidence keeps."""
    folder = options.out / "evidence"
    folder.mkdir(exist_ok=True)
    zero = marks["deploy 2, 1"]
    (folder / "version.txt").write_text((options.out / "version.txt").read_text())
    sentences = {s: all(r["ok"] for r in results if r["sentence"] == s) for s in sorted({r["sentence"] for r in results})}
    info = {"holds": sentences, "load": load.sum if load.process.poll() is not None else None,
            "seconds": {k: round(v - zero, 2) for k, v in marks.items()},
            "commands": [{**c, "sent": round(c["sent"] - zero, 3)} for c in commands]}
    lines = ",\n".join(json.dumps(r) for r in results)
    (folder / "result.json").write_text(hidden(json.dumps(info, indent=1)[:-2] + ',\n "results": [\n' + lines + "\n]}\n"))
    (folder / "visitors.tsv").write_text(visits.table(zero, 1) + "\n")
    (folder / "status.tsv").write_text(hidden(watch.table(zero)))
    names = ("what", "began", "ingress", "method", "url", "status", "version", "image", "color", "pod", "redirect", "set")
    (folder / "browser.tsv").write_text(hidden("\n".join(["\t".join(names), *(
        "\t".join(f"{r[n] - zero:.3f}" if n == "began" else str(r[n] if r[n] is not None else "-") for n in names)
        for r in asked)]) + "\n"))
    for name, times in (("promote", forth), ("rollback", back), ("promote-2", second and second[0])):
        if times:
            visits.between(times[0] - 0.5, times[1] + 1.5).save(folder / f"around-{name}.tsv.gz")
    (folder / "events.jsonl").write_text(hidden("".join(json.dumps({
        "second": round(e["timestamp"] / 1000 - zero, 2), "type": e["type"], "data": e["data"]}) + "\n"
        for e in cluster.events(app=APP) if e["type"].startswith("app."))))
    starts = [x for x in cluster.pods_log.find(by="docker") if x["alloc"].startswith(f"{APP}/")]
    (folder / "containers.tsv").write_text("second\twhat\tmachine\talloc\tgeneration\tcontainer\n" + "".join(
        f"{x['t'] - zero:.2f}\t{x['e']}\t{x['machine']}\t{x['alloc']}\t{x['generation']}\t{x['container'][:12]}\n" for x in starts))
    return folder


def slow(load):
    """What makes the load no measure, or None."""
    if abs(load["rate"] / RATE - 1) > 0.02 or load["late_p99"] > 0.1:
        return f"the load held {load['rate']} of {RATE} requests a second, late_p99 {load['late_p99']} s"
    return None


def main():
    global cluster, watch
    with Cluster(options.name, options.nca, options.out) as cluster:
        cluster.image("3")
        ended = cluster.ended(deploy("1"))
        if not ended or ended["state"] != "ready":
            raise RuntimeError(f"version 1 did not start: {ended}")
        marks.clear()
        first = {c["id"] for c in cluster.containers(APP)}
        seen = cluster.events()[-1]["cursor"]
        watch = Watch()
        load = cluster.visitors(HOST, get=RATE * 0.9, post=RATE * 0.1, visitors=VISITORS)
        time.sleep(VISITORS / RATE * 2)  # every visitor has asked, at both ingress machines
        forth = back = second = None
        try:
            visits = nobody(load)
            if options.control:
                visits = load.stop()
                note("1", "visitors who got version 2", len(visits.visitors("2")))
                return keep(visits, load, forth, back, second)
            the_link()

            forth = command("promote")
            kept = until("the version before is kept", 40, lambda: rollout().get("state") == "kept" and rollout())
            time.sleep(5)
            before = first, {c["id"] for c in cluster.containers(APP) if c["image"] == "1"}
            left = kept["kept_until"] / 1000 - time.time() if kept else None
            back = command("rollback")
            note("5", "seconds that the version before would have been kept for longer", left and round(left, 1))
            expect("5", "the version before was kept when the command was sent", bool(left and left > 0), True, left and left > 0)
            time.sleep(max(0, back[1] + 1 - time.time()))
            without_effect("from 1 s after the return of the command to go back on", 1, "1")
            over("1")
            without_effect("after the way back", 1, "1")
            time.sleep(3)

            new_pods("2", deploy("2")["at"])
            link, token = link_of()
            expect("7", "the token of rollout 2 is another one", tokens[0] != tokens[1], True, tokens[0] != tokens[1])
            without_effect("while rollout 2 is at 0%", 1, "1")
            browser, row = open_link("7", link, token, "m2")
            rows = [browser.ask("browser with the link", m, f"http://{HOST}/") for m in INGRESS]
            expect("7", "the link of rollout 2 before its end", told(rows), {"200 from version 2": 2}, every(rows, 200, "2"))
            forth2 = command("promote")
            over("2", KEEP + 90)
            without_effect("after everybody had the new version and the one before was gone", 2, "2")
            time.sleep(3)
            second = forth2, time.time()

            broken(seen)
            command("rollback")
            time.sleep(1)
            without_effect("from 1 s after the way back at 0% on", 3, "2")
            over("2")
            time.sleep(3)
            visits = load.stop()
            watch.open = False

            judge(visits, forth, back, before, second)
            failed = [v for v in visits if not good(v) or v.status != 200]
            for v in failed[:20]:
                say(f"    {v}")
            expect("6", f"requests without the link that failed, of {len(visits)} recorded and {load.sum['requests']} sent, "
                   f"{len(visits.where(method='POST'))} of them POST, {len(visits.where(ingress='m1'))} at m1", len(failed), 0,
                   not failed and len(visits) == load.sum["requests"])
            in_the_logs("at the level that a cluster has")
            talkative()
            can_be_found()
            return keep(visits, load, forth, back, second)
        except BaseException as error:
            watch.open = False
            expect("-", "the check ran to its end", hidden(repr(error))[:500], "no error", False)
            keep(load.stop(), load, forth, back, second)
            raise


def verdict(folder):
    result = json.loads((folder / "result.json").read_text())
    bad = [r for r in result["results"] if not r["ok"]]
    say(f"{len(results) - len(bad)} of {len(results)} as wanted, {result['holds']}, load {result['load']}")
    for r in bad:
        say(f"BAD ({r['sentence']}) {r['what']}: {r['value']} (wanted {r['wanted']})")
    if why := slow(result["load"]):
        say(f"no verdict: {why}")
        return 3
    if options.control:
        return int(result["holds"]["1"])
    return int(bool(bad))


if options.short:
    end = main()
else:
    with timed():
        end = main()
sys.exit(verdict(end))
