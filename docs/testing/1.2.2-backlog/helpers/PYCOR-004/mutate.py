#!/usr/bin/env python3
"""PYCOR-004: the negative control. Copies the SDK (cp -rL semantics) to DEST/src and patches only the copy so that every
thread uses ONE connection at once: `_take_conn` returns the one shared connection and `_give_back` does nothing, so the
pool's exclusive hand-over is gone. Each raw `send` and `recv` of the connection is made under one mutex only so that the
TLS object is never entered by two threads at the same time (the control must show wrong answers, not a crashed
interpreter). Writes DEST/mutation.diff.

    mutate.py SDK_SRC DEST
"""

import difflib
import shutil
import sys
from pathlib import Path

src, dest = Path(sys.argv[1]), Path(sys.argv[2])
target = dest / "src"
if target.exists():
    shutil.rmtree(target)
shutil.copytree(src, target, symlinks=False, ignore=shutil.ignore_patterns("__pycache__"))
path = target / "nabedra_container_apps" / "_transport.py"
text = path.read_text(encoding="utf-8")
original = text

EDITS = [
    ("_READ = 65536\n",
     "_READ = 65536\n_IO = threading.Lock()  # mutant: one mutex per raw send or recv, never around an exchange\n"),
    ("                    offset += self.sock.send(view[offset:offset + _READ])\n",
     "                    with _IO:\n                        offset += self.sock.send(view[offset:offset + _READ])\n"),
    ("                data = self.sock.recv(_READ)\n",
     "                with _IO:\n                    data = self.sock.recv(_READ)\n"),
    ('''    def _take_conn(self, deadline: float) -> tuple[_Conn, bool]:
        while True:
            with self._lock:
                conn = self._idle.pop() if self._idle else None
            if conn is None:
                break
            if conn.stale():
                conn.close()
                continue
            conn.cancelled = self._closed_event.is_set
            return conn, True
        sock = _connect(self._endpoint, self._ctx, deadline, self._closed_event.is_set)
        return _Conn(sock, self._closed_event.is_set), False
''',
     '''    def _take_conn(self, deadline: float) -> tuple[_Conn, bool]:
        # mutant: one connection that every thread uses at the same time
        with self._lock:
            shared = getattr(self, "_shared", None)
            if shared is not None and shared.sock.fileno() != -1:
                return shared, True
            sock = _connect(self._endpoint, self._ctx, deadline, self._closed_event.is_set)
            shared = _Conn(sock, self._closed_event.is_set)
            self._shared = shared
            return shared, False
'''),
    ('''    def _give_back(self, conn: _Conn) -> None:
        with self._lock:
            if not self._closed_event.is_set() and self._fatal is None and len(self._idle) < MAX_IDLE_CONNECTIONS:
                self._idle.append(conn)
                return
        conn.close()
''',
     '''    def _give_back(self, conn: _Conn) -> None:
        return  # mutant: the connection stays shared, it is never handed back
'''),
]
for old, new in EDITS:
    if text.count(old) != 1:
        sys.exit(f"cannot patch: {text.count(old)} occurrences of {old[:60]!r}")
    text = text.replace(old, new)
path.write_text(text, encoding="utf-8")
diff = "".join(difflib.unified_diff(original.splitlines(True), text.splitlines(True), "sdk/python/src/nabedra_container_apps/_transport.py",
                                    "mutant/_transport.py"))
(dest / "mutation.diff").write_text(diff, encoding="utf-8")
print(diff)
