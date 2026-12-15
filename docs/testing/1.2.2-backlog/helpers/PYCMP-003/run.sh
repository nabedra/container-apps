#!/usr/bin/env bash
# PYCMP-003: the check on the SDK of this clone, then the same check on a patched copy in which an ssl.SSLError
# (other than a certificate verification failure) is no longer turned into a TransportError.
# Usage: bash run.sh   (from anywhere; python3 = 3.14; about 2 minutes per run)
# Exit codes of check.py: the number of failing sections. The product passes all four (WaitTimeoutError is held to
# the 1.2.0 rule); the control must fail FAULTS. The class section alone: check.py --only HIERARCHY.
# The logs under assets/PYCMP-003 of the 1,200 faults come from a run made before that rule was applied to
# HIERARCHY; the FAULTS, SPECS and ARGS code did not change, and hierarchy.log is the later class-only run.
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../../.." && pwd)"
OUT="$REPO/docs/testing/1.2.2-backlog/evidence/assets/PYCMP-003"
mkdir -p "$OUT/control"
cd "$REPO"
echo "commit $(git rev-parse HEAD)  python $(python3 --version 2>&1)  openssl $(openssl version)" | tee "$OUT/run.log"
echo "load $(cut -d' ' -f1-3 /proc/loadavg) at start" | tee -a "$OUT/run.log"
echo "== check on the SDK of this clone ==" | tee -a "$OUT/run.log"
python3 "$HERE/check.py" --out "$OUT" 2>&1 | tee -a "$OUT/run.log"
echo "exit code ${PIPESTATUS[0]}" | tee -a "$OUT/run.log"

TMP="$(mktemp -d /tmp/nca-bl-pycmp003.XXXXXX)"
cp -rL sdk/python/src "$TMP/src"
find "$TMP/src" -name __pycache__ -prune -exec rm -rf {} +
python3 - "$TMP/src/nabedra_container_apps/_transport.py" <<'PY'
import sys
path = sys.argv[1]
text = open(path, encoding="utf-8").read()
old1 = ("            except (OSError, ValueError, _Deadline, _Protocol) as error:\n"
        "                failure = _AttemptFailed(f\"cannot connect")
new1 = ("            except (OSError, ValueError, _Deadline, _Protocol) as error:\n"
        "                if isinstance(error, ssl.SSLError):  # mutant: a TLS failure escapes as it is\n"
        "                    raise\n"
        "                failure = _AttemptFailed(f\"cannot connect")
old2 = ("        except (OSError, ValueError, _Deadline, _Protocol) as error:\n"
        "            fresh = reused and conn is not None")
new2 = ("        except (OSError, ValueError, _Deadline, _Protocol) as error:\n"
        "            if isinstance(error, ssl.SSLError):  # mutant: a TLS failure escapes as it is\n"
        "                raise\n"
        "            fresh = reused and conn is not None")
assert text.count(old1) == 1 and text.count(old2) == 1, (text.count(old1), text.count(old2))
open(path, "w", encoding="utf-8").write(text.replace(old1, new1).replace(old2, new2))
PY
echo "== negative control: a copy of the package in which an ssl.SSLError escapes ==" | tee "$OUT/control/run.log"
diff -u sdk/python/src/nabedra_container_apps/_transport.py "$TMP/src/nabedra_container_apps/_transport.py" | tee -a "$OUT/control/run.log"
mkdir -p "$OUT/control/out"
echo "load $(cut -d' ' -f1-3 /proc/loadavg) at start" | tee -a "$OUT/control/run.log"
NCA_SDK_SRC="$TMP/src" python3 "$HERE/check.py" --out "$OUT/control/out" 2>&1 | tee -a "$OUT/control/run.log"
echo "exit code ${PIPESTATUS[0]}" | tee -a "$OUT/control/run.log"
rm -rf "$TMP"
git status --short sdk daemon | tee -a "$OUT/control/run.log"
echo "git diff of sdk/ and daemon/ (must be empty): $(git diff --stat -- sdk daemon | wc -l) lines" | tee -a "$OUT/control/run.log"
gzip -f "$OUT/faults.tsv" "$OUT/control/out/faults.tsv"  # 1,200 rows each, about 200 KB as text
