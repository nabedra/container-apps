#!/usr/bin/env bash
# Sourced by the hosted performance fleet after removing all nca machines.

start_nomad() {
    local mode=$1 version=1.10.5 machine address enabled server_count clients seed source archive
    local cni_version=v1.6.2 cni_archive="" cni_source=""
    case "$mode" in
        resources-member|jobs) server_count=1 ;;
        *) server_count=3 ;;
    esac
    clients=${#MACHINES[@]}
    [[ $mode != resources-member && $mode != suspicion ]] || clients=$((clients - server_count))
    mkdir -p "$WORK/nomad-release"
    archive="nomad_${version}_linux_amd64.zip"
    source="https://releases.hashicorp.com/nomad/$version"
    (
        cd "$WORK/nomad-release"
        curl -fsSL --retry 3 --max-time 120 "$source/$archive" -o "$archive"
        curl -fsSL --retry 3 --max-time 120 "$source/nomad_${version}_SHA256SUMS" -o SHA256SUMS
        awk -v file="$archive" '$2 == file' SHA256SUMS | sha256sum --strict -c -
        unzip -oq "$archive" nomad
        ./nomad version
        if [[ $mode != suspicion ]]; then
            cni_archive="cni-plugins-linux-amd64-$cni_version.tgz"
            cni_source="https://github.com/containernetworking/plugins/releases/download/$cni_version"
            curl -fsSL --retry 3 --max-time 120 "$cni_source/$cni_archive" -o "$cni_archive"
            curl -fsSL --retry 3 --max-time 120 "$cni_source/$cni_archive.sha256" -o cni.sha256
            awk -v file="$cni_archive" 'NR == 1 {print $1 "  " file}' cni.sha256 | sha256sum --strict -c -
        fi
    )
    printf 'Nomad topology mode=%s servers=%d clients=%d machines=%d\n' \
        "$mode" "$server_count" "$clients" "${#MACHINES[@]}"
    start_machines
    # Do not copy nca into the fresh comparator VMs.
    NCA_BIN= prepare_machines
    seed=$(ip_of m1)
    for machine in "${MACHINES[@]}"; do
        address=$(ip_of "$machine")
        enabled=true
        if [[ $mode == resources-member || $mode == suspicion ]]; then
            (( ${machine#m} > server_count )) || enabled=false
        fi
        docker cp "$WORK/nomad-release/nomad" "$(ctr "$machine"):/usr/local/bin/nomad"
        mx "$machine" install -d -m 0700 /var/lib/nomad /etc/nomad.d
        if [[ $enabled == true && $mode != suspicion ]]; then
            mx "$machine" install -d /opt/cni/bin
            mx "$machine" tar -xzf - -C /opt/cni/bin <"$WORK/nomad-release/cni-plugins-linux-amd64-$cni_version.tgz"
            for plugin in bridge host-local loopback portmap firewall; do
                mx "$machine" test -x "/opt/cni/bin/$plugin"
            done
            printf 'Nomad client=%s cni=%s bridge_prerequisites=true\n' "$machine" "$cni_version"
        fi
        {
            cat <<EOF
name = "$machine"
region = "global"
datacenter = "dc1"
data_dir = "/var/lib/nomad"
bind_addr = "$address"
disable_update_check = true
consul {
  auto_advertise = false
  server_auto_join = false
  client_auto_join = false
}
client {
  enabled = $enabled
  servers = ["$seed:4647"]
}
EOF
            if (( ${machine#m} <= server_count )); then
                printf 'server {\n  enabled = true\n  bootstrap_expect = %d\n' "$server_count"
                if [[ $machine != m1 ]]; then
                    printf '  server_join {\n    retry_join = ["%s:4648"]\n  }\n' "$seed"
                fi
                printf '}\n'
            fi
        } | mx "$machine" sh -ec 'umask 077; cat >/etc/nomad.d/review.hcl'
        mx "$machine" sh -ec 'umask 022; cat >/etc/systemd/system/nomad-review.service' <<'EOF'
[Unit]
After=docker.service
Requires=docker.service
[Service]
ExecStart=/usr/local/bin/nomad agent -config=/etc/nomad.d/review.hcl
Delegate=yes
Restart=no
KillMode=process
[Install]
WantedBy=multi-user.target
EOF
        mx "$machine" systemctl daemon-reload
        mx "$machine" systemctl enable --now nomad-review.service >>"$LOG" 2>&1
    done
    NOMAD_PERF_SERVERS=$server_count
    NOMAD_PERF_CLIENTS=$clients
    export NOMAD_PERF_SERVERS NOMAD_PERF_CLIENTS
}

record_nomad_setup() {
    local machine status
    for machine in "${MACHINES[@]}"; do
        status=$(mx "$machine" systemctl is-active nomad-review.service 2>/dev/null || true)
        printf 'Nomad setup %s service=%s\n' "$machine" "$status"
        # Keep a closed list of startup diagnostics without dumping config, IDs or request bodies.
        mx "$machine" journalctl -u nomad-review.service --no-pager -o cat 2>/dev/null |
            awk 'BEGIN{IGNORECASE=1} /failed to read|error loading configuration|invalid config|permission denied|address already in use|failed to fingerprint|cgroup|failed to start|bootstrap_expect|Error starting agent/ && !/token|secret|certificat|Authorization/ {print}' |
            tail -15 || true
    done
}
