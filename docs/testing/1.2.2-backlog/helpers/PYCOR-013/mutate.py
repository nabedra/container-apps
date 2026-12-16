#!/usr/bin/env python3
"""PYCOR-013 negative control: patch a COPY of the SDK so that its lists are lazy sequences that fetch on first use.

    python3 mutate.py DIR     DIR holds a copy of sdk/python/src (made with cp -rL); only that copy is changed.

``Transport.paginate`` returns a ``collections.abc.Sequence`` that walks the pages when it is first iterated, indexed or
measured, and ``items_of`` (which turns the wire items into the typed values of every list call) returns one too.
``usage.costs`` has its own eager loop and stays a real list.
"""

import sys
from pathlib import Path

root = Path(sys.argv[1]) / "nabedra_container_apps"


def patch(name: str, old: str, new: str) -> None:
    path = root / name
    text = path.read_text(encoding="utf-8")
    assert text.count(old) == 1, (name, old, text.count(old))
    path.write_text(text.replace(old, new), encoding="utf-8")


patch("_transport.py", "PAGE_MAX = 1000\n", '''PAGE_MAX = 1000

import collections.abc as _abc  # mutant


class _LazySeq(_abc.Sequence):  # mutant: a sequence that fetches when it is first used
    def __init__(self, load):
        self._load, self._data = load, None

    def _items(self):
        if self._data is None:
            self._data = list(self._load())
        return self._data

    def __len__(self):
        return len(self._items())

    def __getitem__(self, index):
        return self._items()[index]

    def __iter__(self):
        return iter(self._items())
''')
patch("_transport.py", "        return list(self.iter_pages(path, query=query, limit=limit))\n",
      "        return _LazySeq(lambda: list(self.iter_pages(path, query=query, limit=limit)))  # mutant\n")
patch("_common.py", "from ._transport import Stream, Transport, retries_exhausted\n",
      "from ._transport import Stream, Transport, _LazySeq, retries_exhausted\n")
patch("_common.py", '    return [read(item, f"items[{index}]") for index, item in enumerate(values)]\n',
      '    return _LazySeq(lambda: [read(item, f"items[{index}]") for index, item in enumerate(values)])  # mutant\n')
print("mutant written to", root)
