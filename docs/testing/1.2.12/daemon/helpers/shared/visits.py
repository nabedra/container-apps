"""Reads the lines of load.py and computes what the records ask for. Every time is in seconds since 1970, and a
request belongs to the moment at which it began.

    visits = Visits.read("load.tsv")
    step = visits.between(t0, t0 + 60)      also a Visits, as is visits.where(ingress="m1", method="GET")
    step.share("2")                         0.052: the part of the visitors whose last answer here is version 2
    step.visitors("2")                      the visitors who got version 2 here, a set
    step.mixed()                            those who got more than one version here
    visits.switches()                       every change of a visitor: (time, visitor, from, to)
    visits.first("2"), visits.last("1")     the request, or None
    visits.failed()                         the requests without a good answer, a Visits
    step.save("step.tsv.gz")                only these lines, for the evidence

A visitor's answers count in the order in which they came. Two requests of a visitor under way at the same time have
no order, so they are never a switch.

    python3 visits.py LOAD.tsv [--from T] [--every 1] [--to SECONDS]      a table over time, for the evidence
"""
import argparse
import collections
import gzip

FIELDS = ("id begin end visitor ingress method http status version image color pod sent set reused reason").split()
Visit = collections.namedtuple("Visit", FIELDS)


def parse(line):
    part = line.rstrip("\n").split("\t")
    return Visit(int(part[0]), float(part[1]), float(part[2]), int(part[3]), *part[4:7], int(part[7]),
                 *(None if p == "-" else p for p in part[8:14]), part[14] == "1", None if part[15] == "-" else part[15])


def good(visit):
    """An answer of the app that is no failure of a server. A 404 of the ingress names no version."""
    return 200 <= visit.status < 500 and visit.version is not None


class Visits(list):
    @classmethod
    def read(cls, *paths):
        rows = cls()
        for path in paths:
            with (gzip.open if str(path).endswith(".gz") else open)(path, "rt") as file:
                rows += [parse(line) for line in file if line.endswith("\n")]
        rows.sort(key=lambda v: v.begin)
        return rows

    def save(self, path):
        """Writes these requests as load.py does, for the evidence. A name that ends in .gz is compressed."""
        with (gzip.open if str(path).endswith(".gz") else open)(path, "wt") as file:
            for v in self:
                part = [*v[:1], f"{v.begin:.4f}", f"{v.end:.4f}", *v[3:14], int(v.reused), v.reason]
                file.write("\t".join("-" if p is None else str(p) for p in part) + "\n")

    def between(self, start, end=float("inf")):
        return Visits(v for v in self if start <= v.begin < end)

    def where(self, **fields):
        return Visits(v for v in self if all(getattr(v, name) == value for name, value in fields.items()))

    def failed(self):
        return Visits(v for v in self if not good(v))

    def answered(self):
        return Visits(v for v in self if good(v))

    def versions(self):
        """How many good answers each version gave."""
        return collections.Counter(v.version for v in self if good(v))

    def visitors(self, version=None):
        return {v.visitor for v in self if good(v) and version in (None, v.version)}

    def share(self, version):
        """The part of the visitors that has the version: what the last good answer of each of them was."""
        last = {v.visitor: v.version for v in sorted(self, key=lambda v: v.end) if good(v)}
        return sum(has == version for has in last.values()) / len(last) if last else 0.0

    def request_share(self, version):
        counts = self.versions()
        return counts[version] / counts.total() if counts else 0.0

    def mixed(self):
        had = collections.defaultdict(set)
        for v in self:
            if good(v):
                had[v.visitor].add(v.version)
        return {visitor for visitor, versions in had.items() if len(versions) > 1}

    def switches(self):
        out, last = [], {}
        for v in sorted(self, key=lambda v: v.begin):
            if not good(v):
                continue
            before = last.get(v.visitor)
            if before and before.end <= v.begin and before.version != v.version:
                out.append((v.begin, v.visitor, before.version, v.version))
            if not before or v.end >= before.end:
                last[v.visitor] = v
        return out

    def first(self, version):
        return min((v for v in self if good(v) and v.version == version), key=lambda v: v.end, default=None)

    def last(self, version):
        """The request that began last of those that the version answered."""
        return max((v for v in self if good(v) and v.version == version), key=lambda v: v.begin, default=None)

    def table(self, start=None, every=1.0, until=float("inf")):
        """Lines of text: for each `every` seconds from `start` on, requests, failures, the part of the requests and
        of the visitors that each version has, and the switches back to a version that the visitor had left."""
        if not self:
            return "no requests"
        start = self[0].begin if start is None else start
        versions = sorted({v.version for v in self if good(v)}, key=lambda v: (len(v), v))
        parts, left, had, back = collections.defaultdict(Visits), {}, collections.defaultdict(set), collections.Counter()
        for v in self:
            if v.begin < start + until:
                parts[int((v.begin - start) // every)].append(v)
        for at, visitor, old, new in self.switches():
            had[visitor].add(old)
            if new in had[visitor]:
                back[int((at - start) // every)] += 1
        lines = ["\t".join(["second", "requests", "failed", *(f"requests_{v}" for v in versions),
                            *(f"visitors_{v}" for v in versions), "went_back"])]
        for index in range(min(parts), max(parts) + 1):
            part = parts[index]
            left.update({v.visitor: v.version for v in sorted(part, key=lambda v: v.end) if good(v)})
            has = collections.Counter(left.values())
            lines.append("\t".join([f"{index * every:g}", str(len(part)), str(len(part.failed())),
                                    *(f"{part.request_share(v):.3f}" for v in versions),
                                    *(f"{has[v] / max(1, has.total()):.3f}" for v in versions), str(back[index])]))
        return "\n".join(lines)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("files", nargs="+")
    parser.add_argument("--from", dest="start", type=float, help="the time that is second 0")
    parser.add_argument("--every", type=float, default=1)
    parser.add_argument("--to", type=float, default=float("inf"), help="how many seconds after it")
    args = parser.parse_args()
    print(Visits.read(*args.files).table(args.start, args.every, args.to))
