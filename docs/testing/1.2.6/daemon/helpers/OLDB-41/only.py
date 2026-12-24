import pathlib
import sys

p = pathlib.Path(sys.argv[1])
s = p.read_text()
for old, new in [('releases 1 2 3 4 control\n', 'releases 1 2 3 4\n'), ('for name in s1 s2 s3 s4 control; do', 'for name in s1 s2 s3 s4; do')]:
    assert s.count(old) == 1, old
    s = s.replace(old, new)
p.write_text(s)
