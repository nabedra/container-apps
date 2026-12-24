import pathlib
import sys

p = pathlib.Path(sys.argv[1])
s = p.read_text()
for old, new in [('a b c d e f control\n', 'a b c d e f\n'), ('for name in ("a", "b", "c", "d", "e", "f", "control"):', 'for name in ("a", "b", "c", "d", "e", "f"):')]:
    assert s.count(old) == 1, old
    s = s.replace(old, new)
p.write_text(s)
