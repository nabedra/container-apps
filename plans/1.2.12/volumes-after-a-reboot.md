# Volumes after a reboot

**Until 1.2.11.** A machine that was stopped and started again had its containers and none of their mounts, and started them as they were. An app with a `persistent` or `shared` volume then saw an empty folder on the machine's own disk, wrote there, and was reported ready. The volume itself lost nothing.

**From 1.2.12 on.** Every start of a container that exists mounts its volumes first: after a reboot, after a failed health check and after a crash. A volume that cannot be mounted keeps its container stopped, the pod is `pending` with the reason, and the machine tries again at growing intervals of up to 5 minutes:

```
cannot mount volume data-0: disk vol-0123456789abcdef0 is not attached to this machine (no device names it)
```

Apps without such a volume start first and wait for nothing. A file server that does not answer is given up after 15 seconds, and for the next 60 seconds every volume on that server fails at once with the same reason. It was three minutes for each try, in which the machine started and stopped nothing else.

## For the release notes

- **After the update, restart the apps with a `persistent` or `shared` volume on machines that were rebooted since their last deploy or restart.** The update leaves running containers alone, also one that runs without its volume.
- A `persistent` volume that a deploy drops is detached after its machine has unmounted it. Two limits remain:
  - When the machine was unreachable for less than five minutes and comes back, the detach may be asked seconds before the unmount.
  - The delete of a dropped `shared` volume does not wait for the unmount.
- What an app wrote without its volume is never deleted. It is in the folder under the mount, on the machine that ran it: `/var/lib/nca/volumes/_mounts/<volume id>`. Once the volume is mounted it hides that folder, and the daemon logs the path each time that happens. To read it on that machine, while the app runs:

```sh
mkdir /tmp/below && mount --bind / /tmp/below
ls /tmp/below/var/lib/nca/volumes/_mounts/<volume id>
umount /tmp/below
```
