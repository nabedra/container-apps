"""The verdict of one part of VROLL-005, by the frozen judge.py and others.py of ../VROLL-005.

    python3 part.py OUT LETTER...     OUT: what run.sh wrote with CASES="LETTER ...", others.txt too

Exit 0 only if every sentence of these cases is PASS, every deploy that the record asks for is there (also in (k), (n) and (o),
which have no bound), and each wrong number was seen.

One wrong number of others.py needs a second look. "6 POST without an answer" writes six failures into the last deploy of a case.
(j) has one POST in ten seconds, so there may be fewer than six to write into: on 1.3.0 that deploy took over at once and had
four, and others.py missed the wrong number. Then (2) said nothing about it: at most 5 of 4 can't fail. So this counts the POSTs
of every deploy of (i) and (j). With six or more it fails six of them, one deploy after another, and (2) has to be FAIL each
time. With fewer the sentence is NOT OBSERVED here and the part doesn't pass. The record, its bound of 5 and judge.py stay as
they are. Where the old version is kept, a deploy of (j) is watched for more than 90 s, so it has 8 to 10 POSTs.

(l), (m) and (o) get a line more. Since 1.3.1 a request waits up to 15 s while an update replaces the only pod with a disk.
judge.py takes the pause from when requests were sent. A request that waited 3 s and was then answered well shows it no pause, so
its figures for (o), and those in the INFO lines of (l) and (m), would be too small. waits() takes it from when answers came. The
record gives none of them a bound, and no sentence depends on them.

(e) to (k) get a line more too, since a version that has answered nothing well gets few POSTs. (2) counts what failed at the
visitors. A POST that went to the new version and then to an old pod as well was answered with 200, so (2) would call that good,
though its work may have been done twice. posts() joins the packets with the visitors by the number of the request. It is no
sentence of the record: it prints BESIDE and leaves the verdict alone, and the evidence has to name what it says.
"""
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "VROLL-005"))
from judge import BROKEN, DEPLOYS, POSTS, SILENT, Run, judge, ok, part, why  # noqa: E402
from others import mended  # noqa: E402


def letter(sentence):
    return sentence[-1] if sentence[-1] != ")" else sentence[1:-1]


def quiet(run):
    run.loud = False
    return judge(run)


def six_posts(run, case):
    """Whether (2) can fail in each deploy of `case`, and does with six failures more."""
    held = True
    for d in run.of(case):
        rows = [r for r in run.sent(d, d["t_deploy"], d["t_good_end"]) if r["m"] == "P"]
        if len(rows) <= POSTS[case]:
            print(f"NOT OBSERVED (2){case} deploy {d['n']}: only {len(rows)} POST, so more than {POSTS[case]} could not fail")
            held = False
            continue
        before = [r["st"] for r in rows]
        for r in rows[:POSTS[case] + 1]:
            r["st"] = 0
        run.lines = []
        part(case)(run, case)
        seen = ("FAIL", f"(2){case}") in run.lines
        for r, status in zip(rows, before):
            r["st"] = status
        print(f"{'ok ' if seen else 'WRONG'} (2){case} deploy {d['n']}, {POSTS[case] + 1} of its {len(rows)} POST without an answer: "
              f"{'FAIL' if seen else 'not seen'}")
        held = held and seen
    return held


def waits(run, case):
    """What visitors saw of the pause: the longest time without a good answer, by when answers came, and how long they waited."""
    for d in run.of(case):
        rows = run.sent(d, d["t_deploy"] - 5, d["t_end"])
        well = [d["t_deploy"] - 5, *sorted(r["e"] for r in rows if ok(r) and r["e"] < d["t_end"]), d["t_end"]]
        gap, at = max((b - a, a) for a, b in zip(well, well[1:]))
        long = [r["e"] - r["s"] for r in rows if r["e"] - r["s"] > 1]
        lost = [r for r in rows if not ok(r)]
        print(f"INFO ({case}) {d['n']} by when answers came: none for {gap:.1f} s, from {at - d['t_deploy']:.1f} s after the call"
              f"{' until the end' if at + gap == d['t_end'] else ''}; {len(long)} of {len(rows)} requests waited more than 1 s, the longest {max(long, default=0):.1f} s; "
              f"{len(lost)} failed ({why(lost)})")


APART = 4.0  # s: at most one request that can't be sent again in so long, for each ingress machine
LATE = 0.05  # s that the packet may come after the decision


def posts(run, case):
    """The POSTs that reached a version which never answered well, by the packets, and what their visitors got."""
    for d in run.of(case):
        visitors = {str(r["i"]): r for r in run.sent(d, d["t_deploy"], d["t_good_end"])}
        got = [(r, visitors[r["i"]]) for r in d["got"] if r["i"] in visitors]
        sent = sorted((r["t"], r["g"], r["i"]) for r, v in got if v["m"] == "P")
        first = min((r["t"] for r in d["got"]), default=0)
        near = [b - a for g in (1, 2) for a, b in zip(*[[t for t, at, _ in sent if at == g][n:] for n in (0, 1)])]
        twice = sorted({i for _, _, i in sent if ok(visitors[i])} | {i for n, (_, _, i) in enumerate(sent) if i in {x[2] for x in sent[:n]}})
        lost = [r for i, r in visitors.items() if r["m"] == "P" and not ok(r) and i not in {x[2] for x in sent}]
        elsewhere, later = [r for r in lost if r["s"] < d["t_after"]], [r for r in lost if r["s"] >= d["t_after"]]
        over = next((at for at, state, _ in d["states"] if state == "failed"), None)
        said = "ok" if not twice and not lost and len(got) == len(d["got"]) and all(n >= APART - LATE for n in near) else "LOOK"
        print(f"BESIDE {said} ({case}) {d['n']}: {len(sent)} POST among the {len(d['got'])} requests that reached the version, "
              f"{[(f'm{g}', round(t - first, 1)) for t, g, _ in sent]} s after the first; the nearest two of one ingress machine "
              f"{f'{min(near):.2f} s apart' if near else 'do not exist'}; {len(twice)} of them sent twice or answered with 200 all the same {twice[:5]}; "
              f"{len(elsewhere)} POST failed without reaching it, {len(later)} after its packets were read; {len(d['got']) - len(got)} requests without a visitor; "
              + (f"read as failed {over - first:.1f} s after its first request" if over else "never read as failed"))


def main():
    out, letters = Path(sys.argv[1]), sys.argv[2:]
    if not (out / "deploys.jsonl").exists() or not (out / "others.txt").exists():
        print("NOT OBSERVED: run.sh did not get to the end of its cases. This says nothing about the product\nPART FAIL")
        return 1
    run = Run.read(out)
    results = quiet(run)
    wanted = [s for s in quiet(mended()) if letter(s) in letters]
    good = True
    for sentence in wanted:
        if results.get(sentence) != "PASS":
            print(f"{results.get(sentence, 'NOT OBSERVED')} {sentence}")
            good = False
    for case in letters:
        if len(run.of(case)) != DEPLOYS[case]:
            print(f"NOT OBSERVED ({case}): {len(run.of(case))} of {DEPLOYS[case]} deploys")
            good = False
    print(f"{sum(results.get(s) == 'PASS' for s in wanted)} of {len(wanted)} sentences of {' '.join(letters)} PASS")

    for case in "lmo":
        waits(run, case)
    for case in SILENT + BROKEN + "k":
        posts(run, case)
    said = (out / "others.txt").read_text().splitlines()
    missed = {line for line in said if line.startswith("WRONG")}
    for case in BROKEN:
        if case in letters and results.get(f"(2){case}") == "PASS":
            if six_posts(run, case):
                missed = {m for m in missed if not re.match(rf"WRONG this run, \(2\){case} {POSTS[case] + 1} POST ", m)}
            else:
                good = False
    for line in sorted(missed):
        print(line)
    whole = bool(said) and "CONTROL" in said[-1]
    print(f"others.py: {said[-1] if said else 'wrote nothing'}; {len(missed)} left after the second look")
    good = good and whole and not missed
    print(f"PART {'PASS' if good else 'FAIL'}")
    return 0 if good else 1


if __name__ == "__main__":
    sys.exit(main())
