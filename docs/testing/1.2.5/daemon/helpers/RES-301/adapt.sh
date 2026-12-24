# The 1.2.2 fixtures on a 1.2.5 daemon: `nca install` and `nca init` are `nca setup`. Source from the root of the checkout.
# The config that points a daemon at the delaying Docker proxy is still written first, and `nca setup` / `nca join` read it.
sed -i -e '/mx "\$machine" nca install >>/d' -e '/wait_until 60 "NCA socket on \$machine"/d' \
    -e '/mx "\$machine" systemctl restart nca || exit 2/d' docs/testing/1.2.2-backlog/helpers/RES-301/up.sh
sed -i 's/"--json", "init", "--name"/"--json", "setup", "--name"/' docs/testing/1.2.2-backlog/helpers/shared/restore_lib.py
sed -i -e '/mx "\$machine" nca install >>/,/wait_until 60 "NCA socket on \$machine"/d' -e 's/nca_on m1 init --name/nca_on m1 setup --name/' \
    docs/testing/1.2.0/daemon/helpers/shared/live.sh
sudo apparmor_parser -R /etc/apparmor.d/wg 2>/dev/null || true
