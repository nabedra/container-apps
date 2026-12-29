#!/bin/bash
# Linux clone at the revision below, with the PYBOX helper overlaid.
# run.sh PARENT_OF_NABEDRA_REPOS STAGE_TAR OUTPUT_DIR
set -euo pipefail
here=$(realpath "$(dirname "$0")")
common=docs/testing/1.3.0/daemon/helpers
base=e852f1af8b0b1091a5d71bcf1bdc27b2e21b96b5
[[ $(git rev-parse HEAD) == "$base" ]]
# Specialize the bounded VBOX-001 runner in a disposable directory at
# the same depth. Retain all launch guards, ledger and cleanup checks.
job=$(mktemp -d "$common/pybox.XXXXXXXX")
trap 'rm -f "$job"/{ec2.py,box.sh,launch.sh,check.py,listener.py}; rmdir "$job"' EXIT
sed -e 's/RECORD = "VBOX-001"/RECORD = "PYBOX-001"/' \
    -e "s/^BASE = .*/BASE = \"$base\"/" \
    -e 's/m8i.8xlarge", 2.40, 30/m8i.4xlarge", 1.20, 40/' \
    -e 's/>= 24 and kind/>= 16 and kind/;s/>= 80 \* 1024/>= 64 * 1024/' \
    -e 's|HERE / "registry.py"|HERE / "listener.py"|' \
    -e 's|runs/vbox001-|runs/pybox001-|' \
    -e 's/"first-command"/"python-examples"/' \
    -e '/^    spent = account.spent()/a\    if account.machines("Name=instance-state-name,Values=pending,running"):\n        sys.exit("Another test instance is active")' \
    "$common/VBOX-001/ec2.py" > "$job/ec2.py"
# Install the CDP client only. Chromium is in the guest.
sed -e '/^step=modules/i step=playwright\napt-get -y -q install python3-venv\npython3 -m venv /opt/pw\n/opt/pw/bin/pip install --only-binary=:all: playwright\n/opt/pw/bin/python -c "from playwright.sync_api import sync_playwright"' \
    -e "s|^here=.*|here=$job|" -e '/^step=control/,$d' \
    "$common/VBOX-001/box.sh" > "$job/box.sh"
cat >> "$job/box.sh" <<'END'
/opt/pw/bin/pip list | grep '^playwright ' >> run.txt
step=examples
result=failed
aws s3 cp --quiet run.txt "$AT/ready.txt"
env -i HOME=/root PATH=/usr/sbin:/usr/bin:/sbin:/bin \
    unshare --net bash "$here/launch.sh" >> run.txt
umount work/ready/data
result=passed
step=complete
END
cp "$here"/{check.py,listener.py,launch.sh} "$job/"
bash -n "$job/box.sh"
bash -n "$job/launch.sh"
"$PYTHON" -I -B -u "$job/ec2.py" "$@"
