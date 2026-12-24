"""The audit hook of PYCOR-024. Import this module first in a child process, before the SDK.

``import hook`` installs ``sys.addaudithook``. A window (``with hook.Window() as w``) collects the audit events that
occur inside it; ``w.judged`` is the list of those whose name starts with ``socket.`` or equals ``open`` (the events
the record judges) and ``w.names`` counts every event name in the window. The hook keeps names and the short text
of the arguments of judged events (an address, a path); it never keeps an object.
"""
import sys

_current = []  # the open window's list, or empty when none is open


def _hook(name, args):
    if not _current:
        return
    window = _current[-1]
    judged = name.startswith("socket.") or name == "open"
    window.names[name] = window.names.get(name, 0) + 1
    if judged:
        text = ""
        if name == "open":
            text = "%s mode=%s" % (args[0], args[1])
        elif name == "socket.connect":
            text = "%s" % (args[1],)
        elif name == "socket.getaddrinfo":
            text = "%s:%s" % (args[0], args[1])
        window.judged.append((name, text))


sys.addaudithook(_hook)


class Window:
    def __init__(self):
        self.names = {}
        self.judged = []

    def __enter__(self):
        _current.append(self)
        return self

    def __exit__(self, *exc):
        _current.pop()
        return False

    def summary(self):
        counts = {}
        for name, _ in self.judged:
            counts[name] = counts.get(name, 0) + 1
        return {"judged": len(self.judged), "judged_by_name": counts, "other_names": {k: v for k, v in sorted(self.names.items()) if not (k.startswith("socket.") or k == "open")}}
