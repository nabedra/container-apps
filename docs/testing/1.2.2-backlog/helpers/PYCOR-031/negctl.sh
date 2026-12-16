#!/usr/bin/env bash
# PYCOR-031 negative control: a copy of the SDK whose usage.costs(prices=) also deploys the sheet.
#   negctl.sh make       build the copy in ~/nca123/rel/mut-PYCOR-031/src (cp -rL, never a symlink) and print the diff
#   negctl.sh scripted   run scripted.py on the copy (must fail)
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../../.." && pwd)"
OUT="$REPO/docs/testing/1.2.2-backlog/evidence/assets/PYCOR-031"
MUT="$HOME/nca123/rel/mut-PYCOR-031"
mkdir -p "$OUT"
make_copy() {
    rm -rf "$MUT"
    mkdir -p "$MUT"
    cp -rL "$REPO/sdk/python/src" "$MUT/src"
    find "$MUT/src" -name __pycache__ -prune -exec rm -rf {} +
    python3 - "$MUT/src/nabedra_container_apps/_usage.py" <<'PY'
import sys
path = sys.argv[1]
text = open(path, encoding="utf-8").read()
old = "        rows: builtins.list[CostRow] = []\n        seen: set[str] = set()\n        token: str | None = None\n"
assert text.count(old) == 1, text.count(old)
new = (
    "        if prices is not None:  # mutant: the sheet is also deployed\n"
    "            self._transport.request(\n"
    "                \"POST\", \"/v3/deploy\",\n"
    "                {\"resources\": [{\"kind\": \"prices\", \"spec\": prices.to_dict()}], \"refresh_images\": False, \"dry_run\": False, \"adopt\": []},\n"
    "                write=\"repeatable\",\n"
    "            )\n"
)
open(path, "w", encoding="utf-8").write(text.replace(old, new + old))
PY
}
case "${1:-}" in
make)
    make_copy
    diff -u "$REPO/sdk/python/src/nabedra_container_apps/_usage.py" "$MUT/src/nabedra_container_apps/_usage.py" | tee "$OUT/mutant.diff"
    ( cd "$REPO" && git status --short sdk daemon ) ;;
scripted)
    [ -d "$MUT/src" ] || make_copy
    {
        echo "== negative control: costs(prices=) also deploys the sheet =="
        diff -u "$REPO/sdk/python/src/nabedra_container_apps/_usage.py" "$MUT/src/nabedra_container_apps/_usage.py"
        echo "uptime $(uptime)"
        NCA_SDK_SRC="$MUT/src" python3 "$HERE/scripted.py"
        echo "exit code $? (must not be 0)"
        echo "uptime $(uptime)"
    } 2>&1 | tee "$OUT/scripted-control.log"
    ( cd "$REPO" && git status --short sdk daemon | tee -a "$OUT/scripted-control.log" )
    echo "(an empty list above: the product tree is unchanged)" | tee -a "$OUT/scripted-control.log" ;;
*) echo "usage: negctl.sh make|scripted" >&2; exit 2 ;;
esac
