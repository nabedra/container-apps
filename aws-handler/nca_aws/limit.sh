#!/bin/sh
# nca-aws: gives this machine 8 minutes from its start to join the cluster. The limit is a timer of
# systemd, set before anything else runs, so it also holds when the network, a package manager or
# Docker hangs. A machine that didn't join turns itself off, and AWS deletes it then.
dir=/var/lib/nca-aws
(umask 077 && mkdir -p "$dir")
chmod 700 "$dir"
id=$(cat /var/lib/cloud/data/instance-id 2>/dev/null || echo "${INSTANCE_ID:-this}")
# The folder of an earlier machine can be part of a system image, so the mark names the machine.
printf '%s\n' "$dir/settled-$id" > "$dir/mark"
[ -d "$dir/settled-$id" ] && exit 0
mkdir -p /run/systemd/system
cat > "$dir/end" <<'END'
#!/bin/sh
# end [REASON]: says why this machine didn't join and turns it off, unless it joined.
dir=/var/lib/nca-aws
mkdir "$(cat "$dir/mark")" 2>/dev/null || exit 0
reason=${1:-"$(cat "$dir/step" 2>/dev/null || echo 'starting the system') took longer than 8 minutes"}
last=$(cat "$dir/last" 2>/dev/null)
[ -n "$1" ] || [ -z "$last" ] || reason="$reason: $last"
printf '\nnca-aws: failed: %s\n' "$reason" > /dev/console
rm -f "$dir/join"
sync
sleep 5
systemctl --force --no-wall poweroff
sleep 20
systemctl --force --force --no-wall poweroff
echo o > /proc/sysrq-trigger
END
# Unit files, because systemd-run waits for the timer, the timer for the basic system, and that one for
# cloud-init. Without the default dependencies the timer runs at once, also when the start itself hangs.
for kind in service timer; do
  {
    printf '[Unit]\nDescription=nca-aws: the limit for joining the cluster\nDefaultDependencies=no\n'
    case $kind in
      service) printf '[Service]\nType=oneshot\nExecStart=/bin/sh %s/end\n' "$dir" ;;
      timer) printf '[Timer]\nOnBootSec=8min\nAccuracySec=1s\n' ;;
    esac
  } > "/run/systemd/system/nca-aws-limit.$kind"
done
systemctl daemon-reload
systemctl start --no-block nca-aws-limit.timer
exit 0
