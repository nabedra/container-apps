import pathlib
import sys

p = pathlib.Path(sys.argv[1])
s = p.read_text()
for old, new in [('for mode in main control; do', 'for mode in control; do')]:
    assert s.count(old) == 1, old
    s = s.replace(old, new)
p.write_text(s)
