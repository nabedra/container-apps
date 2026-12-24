"""One line per sentence: PASS, FAIL or NOT OBSERVED, with the number. Exit 0 only if every line is PASS."""
import sys

bad = []
count = [0]


def line(verdict, sentence, number):
    print(f"{verdict} {sentence}: {number}", flush=True)
    count[0] += 1
    if verdict != "PASS":
        bad.append(sentence)


def check(ok, sentence, number):
    """ok is True, False, or None when nothing was observed."""
    line("NOT OBSERVED" if ok is None else "PASS" if ok else "FAIL", sentence, number)


def end():
    print(f"SUMMARY {count[0] - len(bad)} of {count[0]} lines PASS" + (f"; not: {'; '.join(bad)}" if bad else ""))
    sys.exit(0 if count[0] and not bad else 1)
