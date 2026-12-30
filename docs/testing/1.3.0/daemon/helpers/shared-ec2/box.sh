#!/bin/bash
# Prepares one fresh EC2 machine like the laptop and runs one check. Started as root by the boot script of run.py.
set -uo pipefail
cd /opt/nca
. ./job.sh # AT SHARED COMMIT CHANNEL BUILDS PACKAGES COMMAND MINUTES LIVE
export HOME=/root DEBIAN_FRONTEND=noninteractive AWS_DEFAULT_REGION=us-east-1 AWS_REGION=us-east-1
mkdir -p logs out done bin
home=/home/dev
result=machine why=start code=-1
last=$((MINUTES * 60 - 150)) # leaves time to save the output before the machine ends itself

put() { aws s3 cp --quiet "$1" "$AT/$2"; }
clean() { python3 -I -B sanitize.py; }
up() {
    local now
    read -r now _ </proc/uptime
    echo "${now%.*}"
}
say() {
    echo "$(up) $*" >>out/steps.txt
    if [[ -e done/cli ]]; then put out/steps.txt steps.txt; fi
}
as_dev() { # Like a login of the laptop's user. bin/cargo comes first.
    runuser -u dev -- env -i HOME=/home/dev USER=dev LOGNAME=dev SHELL=/bin/bash LANG=C.UTF-8 TERM=dumb \
        PATH=/opt/nca/bin:/home/dev/.cargo/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
        STAGE=/home/dev/stage PROOF=/home/dev/proof BUILD=/home/dev/build RECORD_OUT=/home/dev/out bash -c "$1"
}
finish() {
    touch stop
    for log in logs/*.log; do
        [[ $log == logs/check.log ]] || { echo "== $log"; tail -n 150 "$log"; }
    done | clean >out/setup.txt
    clean <logs/check.log >out/output.txt
    journalctl -b --no-pager -o short-iso-precise -u 'nca*' 2>/dev/null | tail -c 3000000 | clean >out/journal.txt
    dmesg 2>/dev/null | tail -n 300 | clean >out/dmesg.txt
    # What the check wrote to $RECORD_OUT: text only, cleaned one by one.
    (cd $home/out && find . -type f -size -8M -print0) | while IFS= read -r -d '' file; do
        if iconv -f utf-8 -t utf-8 "$home/out/$file" >/dev/null 2>&1; then
            mkdir -p "out/files/$(dirname "$file")"
            clean <"$home/out/$file" >"out/files/$file"
        else
            echo "$file is not text and stays on the machine" >>out/setup.txt
        fi
    done
    say "end $result ($why, exit $code)"
    aws s3 cp --quiet --recursive out "$AT"
    printf '{"result":"%s","why":"%s","code":%d,"seconds":%d}\n' "$result" "$why" "$code" "$(up)" >done.json
    put done.json done.json
}
trap finish EXIT
: >logs/check.log

# The jobs run at the same time and wait only for what they need.
need() {
    local name
    for name; do
        until [[ -e done/$name ]]; do
            if [[ -e done/$name.failed ]] || (($(up) > last)); then return 1; fi
            sleep .2
        done
    done
}
job() {
    (
        begin=$(up)
        (
            set -e
            "do_$1"
        )
        if (($?)); then end=failed; else end=''; fi # not `if (...)`, which would switch `set -e` off
        touch "done/$1${end:+.failed}"
        say "$1 $(($(up) - begin)) s $end"
    ) >"logs/$1.log" 2>&1 &
}
do_cli() {
    curl -fsS --retry 5 --retry-all-errors -o /tmp/cli.zip https://awscli.amazonaws.com/awscli-exe-linux-x86_64.zip
    python3 -I -m zipfile -e /tmp/cli.zip /tmp
    chmod -R a+x /tmp/aws/dist /tmp/aws/install
    /tmp/aws/install >/dev/null
}
do_packages() {
    for _ in 1 2 3 4 5; do
        if apt-get update -q; then break; fi
        sleep 5
    done
    # shellcheck disable=SC2086
    apt-get install -y -q docker.io python3 python3-venv build-essential pkgconf cmake git curl jq zstd openssl strace \
        util-linux e2fsprogs iproute2 nftables bridge-utils $PACKAGES
    command -v docker || apt-get install -y -q docker-cli
    # The checks prove what a machine without XFS tools does, and bring their own. `--package xfsprogs` keeps them.
    if [[ " $PACKAGES " != *" xfsprogs "* ]] && command -v mkfs.xfs; then dpkg --purge --force-depends xfsprogs; fi
    usermod -aG docker dev
    systemctl start docker
    local modules=(kvm_intel xfs loop tun bridge br_netfilter nf_tables overlay veth)
    modprobe -a "${modules[@]}" || {
        apt-get install -y -q "linux-modules-extra-$(uname -r)"
        modprobe -a "${modules[@]}"
    }
    udevadm settle
    [[ -c /dev/kvm && -c /dev/net/tun ]]
}
one() { # KIND SHA256 MODE TARGET
    local file=/var/tmp/$2
    need cli
    aws s3 cp --quiet "$SHARED/$2" "$file"
    echo "$2  $file" | sha256sum -c --quiet -
    chmod 644 "$file"
    case $1 in
        dir) as_dev "mkdir -p '$4' && zstd -dcq $file | tar -xS -C '$4'" ;;
        file) as_dev "cd ~/files && mkdir -p \"\$(dirname '$4')\" && zstd -dcq $file >'$4' && chmod $3 '$4'" ;;
        image)
            need packages
            zstd -dcq "$file" | docker load
            ;;
    esac
    rm "$file"
}
do_objects() {
    local pids=() pid row
    while read -r -a row; do
        (
            set -e
            one "${row[@]}"
        ) &
        pids+=($!)
    done <objects.txt
    for pid in "${pids[@]}"; do wait "$pid"; done
}
do_repo() {
    as_dev "git clone -q --filter=blob:none --no-checkout https://github.com/nabedra/container-apps.git ~/repo &&
        cd ~/repo && git checkout -q --detach $COMMIT && [[ \$(git rev-parse HEAD) == $COMMIT ]]"
}
do_rust() {
    if [[ -z $BUILDS ]]; then return; fi
    as_dev "curl -fsS --retry 5 -o ~/rustup-init https://static.rust-lang.org/rustup/dist/x86_64-unknown-linux-gnu/rustup-init &&
        chmod 755 ~/rustup-init && RUSTUP_INIT_SKIP_PATH_CHECK=yes ~/rustup-init -y -q --no-modify-path --profile minimal \
        --default-toolchain $CHANNEL -c clippy -c rustfmt"
}
do_build() {
    if [[ -z $BUILDS ]]; then return; fi
    need packages
    need repo
    need rust
    local script
    for script in $BUILDS; do as_dev "cd ~/repo && bash '$script' ../build"; done
}

if id ubuntu >/dev/null 2>&1; then userdel -rf ubuntu 2>/dev/null; fi
useradd -m -s /bin/bash -u 1000 dev
echo 'dev ALL=(ALL) NOPASSWD:ALL' >/etc/sudoers.d/dev
chmod 440 /etc/sudoers.d/dev
as_dev 'mkdir -p ~/out ~/files ~/build'
cat >bin/cargo <<'WRAPPER'
#!/bin/bash
# The build scripts of the records spare the laptop: few jobs, no network. This machine is theirs alone.
args=()
while (($#)); do
    case $1 in
        -j | --jobs) shift ;;
        -j* | --jobs=* | --offline) ;;
        *) args+=("$1") ;;
    esac
    shift
done
unset CARGO_BUILD_JOBS
exec "$HOME/.cargo/bin/cargo" "${args[@]}"
WRAPPER
chmod 755 bin/cargo
steps=(cli packages repo rust objects build)
for step in "${steps[@]}"; do job "$step"; done
for step in "${steps[@]}"; do
    if ! need "$step"; then
        why=$step
        exit
    fi
done
as_dev 'cp -a ~/files/. ~/repo/ && rm -rf ~/files'
{
    echo "commit $COMMIT, files changed on top of it:"
    as_dev 'cd ~/repo && git status --porcelain'
    uname -mr
    systemctl --version | head -n 1
    echo "docker $(docker version --format '{{.Server.Version}}')"
    echo "vCPUs $(nproc)"
    grep MemTotal /proc/meminfo
    grep -m1 'model name' /proc/cpuinfo
    as_dev 'cd ~/build/target && find debug release -maxdepth 1 -type f -perm /111 -exec sha256sum {} +'
    (cd $home/stage && sha256sum -- *)
} >out/machine.txt 2>/dev/null
put out/machine.txt machine.txt
if ((LIVE)); then
    while [[ ! -e stop ]]; do
        sleep 20
        clean <logs/check.log >live.txt
        cmp -s live.txt sent.txt || { put live.txt output.txt && cp live.txt sent.txt; }
    done &
fi
why=check
say check starts
result=failed
export -f as_dev
export COMMAND
timeout -k 20 "$((last - $(up)))" bash -c 'as_dev "cd ~/repo && $COMMAND"' >logs/check.log 2>&1 </dev/null
code=$?
if ((code == 0)); then result=passed; fi
if ((code == 124)); then why='time ran out'; fi
