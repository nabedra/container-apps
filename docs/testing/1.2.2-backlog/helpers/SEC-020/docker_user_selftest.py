#!/usr/bin/env python3
"""SEC-020: the DOCKER-USER comparison of fwsnap.py on canned chains, to show what it accepts and what it refuses.

Usage: python3 -I docker_user_selftest.py        (prints one line per case, exit 1 when a case is judged wrong)
The cases are the baseline of the second attempt (the operator's marker rule, the operator's drop, Docker's RETURN) and
the chains a run could end with: nca's line in the right place, in the place the first attempt's binary used (position 1),
between the operator's lines, after Docker's RETURN, twice, and with an operator line lost, moved or added.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fwsnap as f  # noqa: E402

M = "-A DOCKER-USER -m comment --comment sec020-operator-marker"
D = "-A DOCKER-USER -i nca-wg -o nca0 -p tcp -m tcp --dport 8081 -j DROP"
R = "-A DOCKER-USER -j RETURN"
N = "-A DOCKER-USER -i nca-wg -o nca0 -j ACCEPT"
L = "-A DOCKER-USER -i nca-wg -o nca0 -p tcp -m tcp --dport 8082 -j DROP"


def text(*lines):
    return "\n".join(lines) + "\n"


def case(name, base, now, want_ok, **want):
    r = f.docker_user_check(text(*base), text(*now), "nca-wg", "nca0")
    good = r["ok"] == want_ok and all(r[k] == v for k, v in want.items())
    print(("ok   " if good else "WRONG"), f"{name:58s} judged {'same' if r['ok'] else 'DIFFERENT'};",
          {k: r[k] for k in ("others_equal", "nca_copies", "nca_index", "after_operator", "before_return")})
    return good


def main():
    base = [M, D, R]
    results = [
        case("baseline against itself", base, [M, D, R], True),
        case("nca's line after the operator's, before RETURN", base, [M, D, N, R], True, nca_index=2),
        case("nca's line first (the first attempt's binary)", base, [N, M, D, R], False, after_operator=False),
        case("nca's line between the operator's two", base, [M, N, D, R], False, after_operator=False),
        case("nca's line after Docker's RETURN (never reached)", base, [M, D, R, N], False, before_return=False),
        case("operator's drop lost", base, [M, N, R], False, others_equal=False),
        case("operator's lines reordered", base, [D, M, N, R], False, others_equal=False),
        case("two copies of nca's line", base, [M, D, N, N, R], False, nca_copies=2),
        case("an operator line added behind nca's (not in the baseline)", base, [M, D, N, L, R], False, others_equal=False),
        case("Docker 28 style chain without RETURN, nca's line last", [M, D], [M, D, N], True),
        case("Docker 28 style chain without RETURN, nca's line first", [M, D], [N, M, D], False, after_operator=False),
    ]
    results.append(not f.is_churn(D) and f.is_churn("-A FORWARD -o nca0 -j DOCKER"))
    print(("ok   " if results[-1] else "WRONG"), "the operator's drop (names nca0) is not churn; Docker's FORWARD line for nca0 is")
    print("ALL AS EXPECTED" if all(results) else "SOME CASES WRONG")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
