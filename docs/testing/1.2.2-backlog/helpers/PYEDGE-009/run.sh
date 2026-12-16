#!/usr/bin/env bash
# PYEDGE-009: the check on the SDK of this clone against a live cluster (3 controllers and a worker), then the same check on a
# copy of the SDK in which every answer 404 returns None, against a fresh cluster of the same shape.
# Usage: bash run.sh [check|control|all]   (python3 = 3.14; about 25 minutes per stage; needs ~/nca123/bin/live and Docker)
#   LIVE_PREFIX=nca-bl-pyedge009 LIVE_SUBNET_PREFIX=172.31.239 LIVE_CLONE=t12 NCA_BIN=~/nca123/rel/nca-99c364ed
#   SKIP_UP=1: the cluster of the stage is already up (prepare and enroll are not run).
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../../.." && pwd)"
OUT="$REPO/docs/testing/1.2.2-backlog/evidence/assets/PYEDGE-009"
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-pyedge009} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.239} LIVE_CLONE=${LIVE_CLONE:-t12}
export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-99c364ed}
MUT="$HOME/nca123/rel/mut-PYEDGE-009"
mkdir -p "$OUT/control"
cd "$REPO" || exit 2

up() {
    if [ "${SKIP_UP:-0}" != 1 ]; then
        ~/nca123/bin/live prepare >/dev/null 2>&1 && ~/nca123/bin/live enroll >/dev/null 2>&1 || { echo "cluster did not come up" >&2; exit 2; }
    fi
}

stage_check() {
    up
    {
        echo "commit $(git rev-parse HEAD)  python $(python3 --version 2>&1)  openssl $(openssl version)"
        echo "daemon $NCA_BIN sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1)"
        echo "sdk tree sha256 $(cd sdk/python/src/nabedra_container_apps && find . -name '*.py' | sort | xargs sha256sum | sha256sum | cut -d' ' -f1)"
        echo "uptime $(uptime)"
        echo "== check on the SDK of this clone =="
    } | tee "$OUT/run.log"
    python3 -I -B "$HERE/check.py" --out "$OUT" 2>&1 | tee -a "$OUT/run.log"
    echo "exit code ${PIPESTATUS[0]}" | tee -a "$OUT/run.log"
    echo "uptime $(uptime)" | tee -a "$OUT/run.log"
}

stage_control() {
    up
    rm -rf "$MUT"
    mkdir -p "$MUT"
    cp -rL sdk/python/src "$MUT/src"
    find "$MUT/src" -name __pycache__ -prune -exec rm -rf {} +
    python3 - "$MUT/src/nabedra_container_apps" <<'PY'
import sys
base = sys.argv[1]


def patch(name, old, new):
    path = f"{base}/{name}"
    text = open(path, encoding="utf-8").read()
    assert text.count(old) == 1, (name, text.count(old))
    open(path, "w", encoding="utf-8").write(text.replace(old, new))


patch("_transport.py",
      "        return self.exchange(\n"
      "            method, path, body, query=query, write=write, if_match=if_match, redact=redact, budget=budget\n"
      "        ).data\n",
      "        try:\n"
      "            return self.exchange(\n"
      "                method, path, body, query=query, write=write, if_match=if_match, redact=redact, budget=budget\n"
      "            ).data\n"
      "        except NotFoundError:  # mutant: a 404 is an empty answer\n"
      "            return None\n")
patch("_transport.py",
      "        answer = self._call(\n"
      '            "GET", path, target, None, None, None, (), call_deadline, stream=True, attempts=MAX_ATTEMPTS if retry else 1\n'
      "        )\n",
      "        try:\n"
      "            answer = self._call(\n"
      '                "GET", path, target, None, None, None, (), call_deadline, stream=True, attempts=MAX_ATTEMPTS if retry else 1\n'
      "            )\n"
      "        except NotFoundError:  # mutant: a 404 opens an empty stream\n"
      "            return None  # type: ignore[return-value]\n")
patch("_common.py",
      '    if not isinstance(data, dict):\n        raise malformed(what, "expected a JSON object")\n    try:\n        fields = dict(data)\n',
      '    if data is None:  # mutant\n        return None  # type: ignore[return-value]\n'
      '    if not isinstance(data, dict):\n        raise malformed(what, "expected a JSON object")\n    try:\n        fields = dict(data)\n')
with open(f"{base}/status.py", "a", encoding="utf-8") as handle:
    handle.write('''

def _mutant_none_decoders() -> None:  # mutant: an empty answer decodes to None
    import inspect
    for cls in list(globals().values()):
        if inspect.isclass(cls) and isinstance(vars(cls).get("_from_wire"), classmethod):
            def wrap(orig):
                def _from_wire(klass, data, *args, **kwargs):
                    return None if data is None else orig(klass, data, *args, **kwargs)
                return classmethod(_from_wire)
            cls._from_wire = wrap(vars(cls)["_from_wire"].__func__)


_mutant_none_decoders()
''')
PY
    {
        echo "== negative control: a copy of the SDK in which every 404 returns None =="
        diff -ru sdk/python/src "$MUT/src" | grep -v '^Only in'
        echo "mutant tree sha256 $(cd "$MUT/src/nabedra_container_apps" && find . -name '*.py' | sort | xargs sha256sum | sha256sum | cut -d' ' -f1)"
        echo "uptime $(uptime)"
    } | tee "$OUT/control/run.log"
    NCA_SDK_SRC="$MUT/src" python3 -I -B "$HERE/check.py" --out "$OUT/control" 2>&1 | tee -a "$OUT/control/run.log"
    echo "exit code ${PIPESTATUS[0]} (must not be 0)" | tee -a "$OUT/control/run.log"
    echo "uptime $(uptime)" | tee -a "$OUT/control/run.log"
    rm -rf "$MUT"
    git status --short sdk daemon | tee -a "$OUT/control/run.log"
    echo "(an empty list above: the product tree is unchanged)" | tee -a "$OUT/control/run.log"
}

stage_wf() {
    # The one rerun of a part (expectations.md X8): run on the cluster that `check` left, before `live clean`.
    mkdir -p "$OUT/rerun-wf"
    {
        echo "commit $(git rev-parse HEAD)"
        echo "uptime $(uptime)"
        echo "== part wf (well-formed unknown IDs) =="
    } | tee "$OUT/rerun-wf/run.log"
    python3 -I -B "$HERE/check.py" --part wf --out "$OUT/rerun-wf" 2>&1 | tee -a "$OUT/rerun-wf/run.log"
    echo "exit code ${PIPESTATUS[0]}" | tee -a "$OUT/rerun-wf/run.log"
    echo "uptime $(uptime)" | tee -a "$OUT/rerun-wf/run.log"
}

case ${1:-all} in
    wf) stage_wf ;;
    check) stage_check ;;
    control) stage_control ;;
    all)
        stage_check
        stage_wf
        ~/nca123/bin/live clean
        stage_control
        ~/nca123/bin/live clean
        ;;
    *) echo "usage: run.sh [check|control|all]" >&2; exit 2 ;;
esac
