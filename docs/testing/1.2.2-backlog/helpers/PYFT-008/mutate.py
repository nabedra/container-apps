"""The negative control of PYFT-008: patch a COPY of the SDK (python3 mutate.py COPY_OF_src) so that a stream that is released
keeps its connection: Stream._release no longer closes the socket, it keeps the connection in a module list. Everything else
(framing, errors, ending a loop, the clean end of a body, which closes the socket itself) is unchanged."""
import sys
from pathlib import Path

path = Path(sys.argv[1]) / "nabedra_container_apps" / "_transport.py"
text = path.read_text(encoding="utf-8")
old = "        if conn is not None:\n            conn.close()\n\n    def __iter__(self) -> Stream:\n"
new = "        if conn is not None:\n            _LEAKED.append(conn)  # mutant: the connection is kept after the caller left\n\n    def __iter__(self) -> Stream:\n"
assert text.count(old) == 1, text.count(old)
text = text.replace(old, new)
marker = "class Stream:\n"
assert text.count(marker) == 1
text = text.replace(marker, "_LEAKED: list = []  # mutant\n\n\n" + marker)
path.write_text(text, encoding="utf-8")
