# The committed checks of the 1.2.2 backlog call `nca install` and `nca init`; 1.2.5 has `nca setup`, which does both.
# Source this from the root of a throw-away checkout on a runner, before the check.
H=docs/testing/1.2.2-backlog/helpers
sed -i -E '/^ *mx .*nca install/{N; /test -S/d; s/^[^\n]*\n//}; s/nca_on m1 init /nca_on m1 setup /' docs/testing/1.2.0/daemon/helpers/shared/live.sh $H/FT-017/up.sh $H/shared/fleet.sh $H/RES-302/up.sh $H/IDM-010/up.sh
sed -i 's/"nca", "--json", "init",/"nca", "--json", "setup",/' $H/shared/restore_lib.py
sed -i 's/nca_json("m1", "init",/nca_json("m1", "setup",/' $H/RES-303/check.py
