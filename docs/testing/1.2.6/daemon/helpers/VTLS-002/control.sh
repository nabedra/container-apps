#!/usr/bin/env bash
# Writes control.patch from the tree this is run in: a certificate that is there is never due again. Run it
# again when the patch no longer applies to the commit under test.  control.sh
set -euo pipefail
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
cd "$here/../../../../../.."
python3 -I - daemon/src/acme/mod.rs "$here/control.patch" <<'PY'
import difflib, re, sys
source = open(sys.argv[1]).read().splitlines(keepends=True)
# The body of `due`, which says when a domain is ordered next: the line after its signature.
starts = [i for i, line in enumerate(source) if re.search(r"\bfn due\(", line)]
assert len(starts) == 1, "acme/mod.rs has no single `fn due(`: find where an order becomes due"
at = starts[0]
while not source[at].rstrip().endswith("{"):
    at += 1
added = ["        // Control of VTLS-002: a certificate that is there is never renewed.\n",
         "        if row.id.is_some() {\n", "            return Millis::MAX;\n", "        }\n"]
changed = source[: at + 1] + added + source[at + 1 :]
# One line of context on each side, so that changes around it do not stop the patch.
diff = difflib.unified_diff(source, changed, "a/daemon/src/acme/mod.rs", "b/daemon/src/acme/mod.rs", n=1)
open(sys.argv[2], "w").write("".join(diff))
PY
cat "$here/control.patch"
git apply --check "$here/control.patch" && echo "applies"
