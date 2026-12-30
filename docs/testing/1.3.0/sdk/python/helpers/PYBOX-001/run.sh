#!/bin/bash
# bash run.sh BUILD_DIR WP0_FIXTURE STAGE SANDBOX_IMAGE [all|dry|list]
# The launcher of VBOX-003 supplies the private network, mounts, registry, signed runtime and cleanup. This file
# adds the origin of the examples, their names, the wildcard of the sandbox domain and room for six guests.
# `dry` prepares all of it and ends before the first example. `list` runs the examples of section 4 alone.
set -euo pipefail
here=$(realpath "$(dirname "$0")")
if [[ $1 == --origin ]]; then # in the network of the check, in its work directory
    ip netns add pybox-origin
    ip -n pybox-origin link set lo up
    ip link add outside type veth peer name origin netns pybox-origin
    ip addr add 10.95.0.1/24 dev outside
    ip link set outside up
    ip -n pybox-origin addr add 10.95.0.2/24 dev origin
    ip -n pybox-origin link set origin up
    # Every address of the examples ends here. There is no default route: EC2 and its metadata stay out of reach.
    for addr in 11.55.0.1 10.0.5.20; do
        ip -n pybox-origin addr add "$addr/32" dev lo
        ip route add "$addr/32" via 10.95.0.2
    done
    sysctl -qw net.ipv4.ip_forward=1
    names=(github.com api.github.com gist.github.com api.anthropic.com registry.npmjs.org)
    printf '127.0.0.1 localhost\n11.55.0.1 %s\n' "${names[*]}" >hosts
    openssl req -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -subj /CN=fixture \
        -keyout origin.key -out origin.csr 2>/dev/null
    printf '%s\n' "subjectAltName=$(printf 'DNS:%s,' "${names[@]}" | sed 's/,$//')" \
        'basicConstraints=critical,CA:FALSE' 'extendedKeyUsage=serverAuth' >origin.ext
    openssl x509 -req -in origin.csr -CA ca.crt -CAkey ca.key -CAcreateserial -days 1 \
        -extfile origin.ext -out origin.crt 2>/dev/null
    exit
fi
daemon=$(realpath "$here/../../../../daemon/helpers")
build=$(realpath "$1")
[[ ${5:-all} =~ ^(all|dry|list)$ ]]
launcher=$build/pybox.sh
sed -e "s|^here=.*|here=$here|" -e "s|^common=.*|common=$daemon/VBOX-024|" \
    -e 's/vbox003/pybox/g; s/wake\.test/box.example.com/g; s/40G/210G/; s|target/debug|target/release|' \
    -e "/^    openssl req/i\\    mount --bind \"\$PWD/hosts\" /etc/hosts\n    bash \"$daemon/VBOX-019/web-root.sh\"" \
    -e 's/-CA ca.crt -CAkey ca.key/-CA web-root.crt -CAkey web-root.key/' \
    -e "s|exec python3 -I|exec \"$build/pw/bin/python\" -I|" \
    -e '/^    set +e$/a\    ip netns del pybox-origin; ip netns del pybox-db 2>/dev/null' \
    -e "/^    git rev-parse HEAD/i\\    cp \"$build/aws-image\" \"\$work/\"\n    docker save --platform linux/amd64 hello-world:latest -o \"\$work/hello-world.tar\"" \
    -e "/^unshare --mount/i\\bash \"$here/run.sh\" --origin" \
    -e "s|bash \"\$here/run.sh\" --inside|bash \"$launcher\" --inside|; s|bash \"\$here/run.sh\" --check|bash \"$launcher\" --check|" \
    -e 's/sha256sum host good/sha256sum host nca good/' \
    "$daemon/VBOX-003/run.sh" >"$launcher"
bash -n "$launcher"
echo "AWS helper image $(cat "$build/aws-image")"
"$build/pw/bin/pip" list 2>/dev/null | grep '^playwright '
exec bash "$launcher" "$@"
