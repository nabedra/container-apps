"""Tests of the Python SDK client core, the spec classes and the result types.

Run from ``sdk/python``::

    python3 -m unittest discover -s tests

The tests use only the standard library and the package's public names, plus the local fake
cluster endpoint of ``tests/support``. This shim makes ``tests/`` importable as a top-level
directory (``import support``) when the suite is started as the package ``tests``.
"""

import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)
