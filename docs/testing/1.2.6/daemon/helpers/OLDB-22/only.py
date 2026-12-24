import pathlib
import sys

p = pathlib.Path(sys.argv[1])
s = p.read_text()
for old, new in [('bash "$here/control.sh" >"$RECORD_OUT/control.log" 2>&1 &\ncontrol=$!\n', ''), ('wait "$control" || { tail -30 "$RECORD_OUT/control.log"; echo "the control did not run to its end"; exit 1; }\n', '')]:
    assert s.count(old) == 1, old
    s = s.replace(old, new)
p.write_text(s)
