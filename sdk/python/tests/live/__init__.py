"""SDK live tests: the SDK against a real cluster (one `nca` daemon per machine, real Docker).

They run only when ``NCA_ENDPOINT`` and ``NCA_API_KEY`` are set, so the ordinary suite
(``python -m unittest discover -s tests -t .``) skips every one of them. They need Python 3.11+ and
the SDK source, nothing else::

    cd sdk/python
    NCA_ENDPOINT=https://10.0.1.10:7400 NCA_API_KEY=nca_v1... PYTHONPATH=src \\
        python -m unittest discover -v -s tests/live -t .

Optional environment (a test whose variable is missing is skipped, never passed):

- ``NCA_OTHER_ENDPOINTS``: comma-separated endpoints of other controllers (SDK-02).
- ``NCA_ROUTE_HOSTS``: comma-separated addresses of the ingress machines, port 80 (route checks).
- ``NCA_BAD_SAN_ENDPOINT``: an endpoint that reaches a controller under a name its certificate
  does not cover (SDK-01).
- ``NCA_LIVE_PREFIX``: prefix of every app, cron and secret the tests create (default ``lt``). The
  tests remove what they create; a leftover with that prefix is from a crashed run.

Test names carry the acceptance test of ``plans/1.1.0/implementation.md`` they show
(``test_sdk_08_...``). Images are small public ones (``busybox:stable``); the machines need the
image or a registry that has it.
"""

import os
import sys

# The ordinary suite loads this package before ``tests/support`` puts the source tree on the path.
_SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "src")
try:
    import nabedra_container_apps  # noqa: F401
except ImportError:  # not installed: use the source tree
    sys.path.insert(0, _SRC)
