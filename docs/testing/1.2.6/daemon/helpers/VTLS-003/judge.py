#!/usr/bin/env python3
"""VTLS-003: judge what drive.py recorded. It only reads; see EXPECTED.md for what counts as true.

    judge.py product RECORD.json     one line per sentence; exit 0 only if every line is PASS
    judge.py control RECORD.json     the same for 1.2.5; exit 0 only if (a) to (c) show no reason
"""
import json
import re
import sys

MESSAGE_WINDOW = 60  # s from the deploy's answer, the record's own number
FIX_WINDOW = 60  # s after the fix (a, b, d) or after the shown next try (the others)
AFTER_NEXT_TRY = ("c", "e", "f", "g")
CAUSES = ("a", "b", "c", "d", "e", "f", "g")
HOUR = 3600
LEDGER_MIN = 70 * 60
MOST_FAILURES = 5


def pattern(cause, record, case):
    """The sentence of the plan's table for one cause, with the real domain and address."""
    env = record["env"]
    domain = re.escape(case["domain"])
    authority = re.escape(env["authority"]) + r"(?::\d+)?"
    machines = env["machines"]
    ids = "|".join(re.escape(m["id"]) for m in machines.values())
    ips = "|".join(re.escape(m["ip"]) for m in machines.values())
    if cause in ("a",):
        # An address NCA knows, or the machine's name when it knows only private ones (plan, "When it fails").
        return rf"{domain} has no DNS record\. Point it at (?:(?:{ips})|the public address of machine (?:{ids}))"
    if cause in ("b", "ledger"):
        return (rf"{domain} points at {re.escape(env['outside_ip'])}, which is not answering as this cluster"
                r"(?:\. If that is your cluster, open ports 80 and 443 in its firewall)?")
    if cause == "c":
        return (rf"{authority} can't reach (?:{re.escape(case['address'])}|the public address of machine (?:{ids}))"
                r" on port 80 or 443\. Open them in your firewall")
    if cause == "d":
        return rf"another program on machine {re.escape(case['machine_id'])} uses port 80"
    if cause == "e":
        names = "|".join(re.escape(n) for n in env["caa_identities"])
        return rf"the CAA record of {domain} doesn't allow (?:{names})"
    if cause == "f":
        below = re.escape(case["registered_domain"])
        return (rf"{authority} allows 50 new certificates a week for (?:{below}|{domain})\. "
                r"Next try: \d{4}-\d\d-\d\d \d\d:\d\d UTC\. A wildcard certificate of your own avoids this")
    if cause == "g":
        return rf"this cluster can't reach {authority}"
    raise ValueError(cause)


class Lines:
    def __init__(self):
        self.bad = 0

    def say(self, result, ident, text, detail=""):
        self.bad += result != "PASS"
        print(f"{result:12} {ident:8} {text}" + (f" [{detail}]" if detail else ""))

    def holds(self, ok, ident, text, detail=""):
        self.say("PASS" if ok else "FAIL", ident, text, detail)


def first(samples, since, test):
    """Seconds after `since` of the first sample for which `test` holds, else None."""
    for sample in samples:
        if test(sample):
            return round(sample["t"] - since, 1)
    return None


def shown(samples, window, since):
    """What was shown last within the window, for a FAIL line."""
    reasons = [s.get("status_reason") or s.get("list_reason") for s in samples if s["t"] - since <= window]
    reasons = [r for r in reasons if r]
    return repr(reasons[-1][:200]) if reasons else "no reason shown"


def failed_events(record, domain):
    """certificate.failed for one domain as the receiver got them, one per event id."""
    seen = {}
    for delivery in record["events"]:
        event = delivery.get("event") or {}
        if event.get("type") == "certificate.failed" and (event.get("data") or {}).get("domain") == domain:
            seen.setdefault(event.get("id"), delivery)
    return list(seen.values())


def message(lines, cause, record, case, letter):
    samples, since = case["samples"], case["deployed_at"]
    if not samples:
        lines.say("NOT OBSERVED", letter + ".1", f"({letter}) no sample was taken")
        return
    want = re.compile(pattern(cause, record, case))
    status = first(samples, since, lambda s: s.get("status_reason") and want.fullmatch(s["status_reason"].rstrip(".")))
    lines.holds(status is not None and status <= MESSAGE_WINDOW, letter + ".1",
                f"({letter}) the message is in the app's status within {MESSAGE_WINDOW} s",
                f"after {status} s" if status is not None else shown(samples, MESSAGE_WINDOW, since))
    listed = first(samples, since, lambda s: any(want.search(line) for line in s.get("list_text", [])))
    lines.holds(listed is not None and listed <= MESSAGE_WINDOW, letter + ".2",
                f"({letter}) the message is in `nca cert list` within {MESSAGE_WINDOW} s",
                f"after {listed} s" if listed is not None else shown(samples, MESSAGE_WINDOW, since))


def event(lines, cause, record, case, letter):
    got = failed_events(record, case["domain"])
    ident, text = letter + ".3", f"({letter}) exactly one certificate.failed event, with domain, reason and next_try"
    if len(got) != 1:
        lines.say("FAIL", ident, text, f"{len(got)} events")
        return
    delivery, data = got[0], got[0]["event"]["data"]
    after = round(delivery["t"] - case["deployed_at"], 1)
    reason = str(data.get("reason") or "")
    ok = (re.fullmatch(pattern(cause, record, case), reason.rstrip(".")) is not None
          and data.get("next_try") is not None and delivery.get("signature_ok") and after <= MESSAGE_WINDOW)
    lines.holds(ok, ident, text, f"1 event after {after} s, next_try={data.get('next_try')}, "
                f"signed={delivery.get('signature_ok')}, reason={reason[:160]!r}")


def fixed(lines, cause, case, letter):
    ident = letter + ".4"
    by_next_try = cause in AFTER_NEXT_TRY
    text = (f"({letter}) after the fix, a valid certificate without a command, "
            + (f"by the shown next_try plus {FIX_WINDOW} s" if by_next_try else f"within {FIX_WINDOW} s"))
    if case.get("fixed_at") is None:
        lines.say("NOT OBSERVED", ident, text, "the cause was never fixed")
        return
    if by_next_try:
        next_try = case.get("shown_next_try")
        if next_try is None:
            lines.say("FAIL", ident, text, "no next_try was shown when the cause was fixed")
            return
        deadline = max(next_try / 1000, case["fixed_at"]) + FIX_WINDOW
    else:
        deadline = case["fixed_at"] + FIX_WINDOW
    ok_at = case.get("https_ok_at")
    if ok_at is None:
        lines.say("FAIL", ident, text, f"no valid certificate; last error {case.get('https_error')!r}")
        return
    if ok_at < case["fixed_at"]:
        lines.say("FAIL", ident, text, "a valid certificate was there before the cause was fixed")
        return
    detail = f"{round(ok_at - case['fixed_at'], 1)} s after the fix"
    if by_next_try:
        detail += f", next_try {round(case['shown_next_try'] / 1000 - case['fixed_at'])} s after the fix"
    lines.holds(ok_at <= deadline, ident, text, detail)


def only_port_80(lines, record):
    case = record["causes"].get("d1")
    text = "(d) with only port 80 taken the certificate is there within 60 s"
    if not case:
        lines.say("NOT OBSERVED", "d.5", text)
        lines.say("NOT OBSERVED", "d.6", "(d) the machine names the program")
        return
    ok_at = case.get("https_ok_at")
    after = None if ok_at is None else round(ok_at - case["deployed_at"], 1)
    lines.holds(after is not None and after <= 60, "d.5", text,
                f"after {after} s" if after is not None else f"never; {case.get('https_error')!r}")
    name = record["env"]["holder_name"]
    lines.holds(bool(case.get("machine_names_program")), "d.6", f"(d) the machine names the program ({name})",
                case.get("machine_said", "nothing in `nca machine get` or its journal"))


def ledger(lines, record):
    failures = {}
    for f in record.get("authority_failures") or []:
        failures.setdefault(f["domain"], []).append(f["t"])
    text = f"in the authority's log no domain has more than {MOST_FAILURES} failed validations in any 60 minutes"
    worst, where = 0, None
    for domain, times in failures.items():
        times.sort()
        start = 0
        for end, t in enumerate(times):
            while t - times[start] >= HOUR:
                start += 1
            if end - start + 1 > worst:
                worst, where = end - start + 1, domain
    stuck = record["causes"].get("ledger")
    if not record.get("authority_log_ok") or not stuck:
        lines.say("NOT OBSERVED", "L.1", text, "the authority's log was not read")
        lines.say("NOT OBSERVED", "L.2", "one domain was left failing for 70 minutes")
        return
    lines.holds(worst <= MOST_FAILURES, "L.1", text, f"worst {worst} ({where}); "
                + ", ".join(f"{d} {len(t)}" for d, t in sorted(failures.items())))
    left = stuck.get("observed_until", stuck["deployed_at"]) - stuck["deployed_at"]
    mine = len(failures.get(stuck["domain"], []))
    ok = left >= LEDGER_MIN and mine >= 2 and stuck.get("https_ok_at") is None
    lines.say("PASS" if ok else "NOT OBSERVED", "L.2", "one domain was left failing for 70 minutes",
              f"{left / 60:.1f} min, {mine} failed validations in all")
    got = failed_events(record, stuck["domain"])
    lines.holds(len(got) == 1, "L.3", "one certificate.failed event for it in all that time", f"{len(got)} events")


def steady(lines, record):
    s = record.get("steady") or {}
    text = "the second app answers every request of a steady 10 a second"
    if not s.get("total"):
        lines.say("NOT OBSERVED", "S.1", text)
        return
    covered = s["first"] <= record["first_deploy"] and s["last"] >= record["last_event"] - 1
    rate_ok = s["total"] / max(1e-9, s["last"] - s["first"]) >= 9.5 and s["max_gap"] <= 2
    if not (covered and rate_ok):
        result = "NOT OBSERVED"
    else:
        result = "PASS" if s["failed"] == 0 else "FAIL"
    lines.say(result, "S.1", text,
              f"{s['total']} requests in {s['last'] - s['first']:.0f} s, {s['failed']} failed, longest gap "
              f"{s['max_gap']:.2f} s, slowest {s['slowest_ms']} ms" + (f"; {s['errors']}" if s["failed"] else ""))
    lines.holds(len(s["serials"]) == 1 and s["tls_failed"] == 0, "S.2", "its existing certificate keeps being served",
                f"{len(s['serials'])} serial number(s), {s['tls_failed']} failed handshakes")


def product(record):
    lines = Lines()
    for letter in CAUSES:
        case = record["causes"].get(letter)
        if not case:
            for n, what in ((1, "status"), (2, "cert list"), (3, "event"), (4, "fix")):
                lines.say("NOT OBSERVED", f"{letter}.{n}", f"({letter}) {what}: not run")
            continue
        message(lines, letter, record, case, letter)
        event(lines, letter, record, case, letter)
        fixed(lines, letter, case, letter)
    only_port_80(lines, record)
    ledger(lines, record)
    steady(lines, record)
    return lines.bad


def control(record):
    """1.2.5 shows no reason for (a) to (c): its own message sentence must not hold there."""
    bad = 0
    for letter in ("a", "b", "c"):
        case = record["causes"].get(letter)
        samples = case["samples"] if case else []
        if not case or len(samples) < 10 or samples[-1]["t"] - case["deployed_at"] < MESSAGE_WINDOW \
                or not case.get("deployed"):
            bad += 1
            print(f"NOT OBSERVED control {letter}: {len(samples)} samples, deployed={bool(case and case.get('deployed'))}")
            continue
        reasons = {s[k] for s in samples for k in ("status_reason", "list_reason") if s.get(k)}
        want = re.compile(pattern(letter, record, case))
        said = [line for s in samples for k in ("status_text", "list_text") for line in s.get(k, []) if want.search(line)]
        ok = not reasons and not said
        bad += not ok
        print(f"{'PASS' if ok else 'FAIL':12} control {letter}: 1.2.5 shows no reason over {len(samples)} samples in "
              f"{samples[-1]['t'] - case['deployed_at']:.0f} s [{sorted(reasons) or said[:2] or 'none'}]")
    return bad


def main():
    kind, path = sys.argv[1], sys.argv[2]
    with open(path) as file:
        record = json.load(file)
    bad = product(record) if kind == "product" else control(record)
    print(f"{kind}: {bad} sentence(s) not passing" if bad else f"{kind}: every sentence holds")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
