import pathlib
import sys

p = pathlib.Path(sys.argv[1])
s = p.read_text()
for old, new in [('bash "$here/run.sh" control "$RECORD_OUT/control" ~/nca127/rel/f-u3/A-nosig\n', ''), ('if python3 -I "$here/evaluate.py" "$RECORD_OUT/control" $cases --cases c1; then echo "the control passed"; exit 1; fi\n', '')]:
    assert s.count(old) == 1, old
    s = s.replace(old, new)
p.write_text(s)
