# VBOX-010 laptop clients

[native.py](native.py) runs on the real Linux, macOS and Windows hosts that
GitHub lends, with the clients built as a release builds them. The cluster
runs on another machine, because only Linux with KVM can hold it.
[check.py](check.py) is the earlier check with client and cluster on one
Linux host.

## Three systems, one cluster

```text
GitHub runner (linux, macos, windows)        machine with KVM, 45 minutes at most
native.py -> shipped nca, ssh, scp, rsync    443 -> relay.py -> API of the controller
             VS Code with Remote SSH          80 -> relay.py -> serve.py (clock, revoke)
```

- **Credential.** Each job makes a key pair and uploads its public half as an
  artifact. [ec2.py](ec2.py), which started the run, takes it only from that
  run and gives it to the machine. `serve.py` seals one administrator's key
  of this throwaway cluster to it (CMS, AES-256-GCM, RSA-OAEP). The job
  accepts it only if it names the certificate authority given at the start.
  The key ends after 45 minutes. The job uses it for the context, the quota
  and the sandbox keys, then has it revoked and checks that it is refused.
  All other steps use sandbox keys. `serve.py` revokes every key before it
  ends.
- **Certificate.** The API's certificate names the machine's public address
  and the client verifies it. A dry run shows that a certificate of another
  authority is refused.
- **Editor.** [editor/](editor) is a small extension for the local half of
  VS Code. It opens the sandbox's folder through the `*.box` entry, changes
  a file, saves it and reads it back. The sandbox's side then checks the file
  with `nca box run`. The guest has no internet, so Remote SSH copies its
  server there over SSH.
- **Order.** The first system has the cluster to itself. The others get their
  credential when it is done, at the latest after 12 minutes.
- **Ends within 5 s.** Counted from before the revoke request leaves the
  runner, or from the key's expiry by the controller's clock less the error
  of the clock comparison.
- **No public listener.** With SSH and the forward open, the check reads the
  listening ports of the laptop, of the guest and of the controller's
  namespace. The API's own port shows that the last table sees listeners.
- **rsync on Windows** comes from MSYS2 with its own ssh. MSYS2 has a home
  directory of its own, so `db_home: windows` in its `/etc/nsswitch.conf`
  lets that ssh find the files under the Windows profile. macOS uses the
  rsync it ships with.

[clients.yml](clients.yml) is the workflow. Put it in place of
`.github/workflows/record.yml` on a test branch that is never merged.

```bash
gh workflow run record.yml --ref TEST_BRANCH -f record=VBOX-010 -f ref=BRANCH -f command=offline
gh workflow run record.yml --ref TEST_BRANCH -f record=VBOX-010 -f ref=BRANCH -f command=driver
gh run download DRIVER_RUN -n driver -D ../prebuilt && chmod 755 ../prebuilt/target/debug/*
python3 -I -B -u docs/testing/1.3.0/daemon/helpers/VBOX-010/ec2.py SETTINGS_ROOT OUT ../prebuilt \
    TEST_BRANCH BRANCH linux,macos,windows full
```

`offline` needs no cluster and reaches no sentence of the record. It tries
the client, contexts against a local stub, `ssh-config` and the editor
against a practice host, and it leaves the built clients in the cache for
the runs with a cluster. `dry` does the same with the clients already in the
cache. `probe` instead of `full` tries only the way of the
credential. The machine comes from the [shared runner](../shared-ec2/README.md).

## One Linux host

Use a fresh Linux x86_64 clone with the [VBOX-023 prerequisites](../VBOX-023/README.md),
iproute2, nftables, OpenSSH and rsync. Have the Ubuntu image, BusyBox
and registry in the local Docker cache. Use an exclusive KVM host. Set
`proof` to the XFS tools directory and `stage` to the staged runtime.
The staged disk includes the guest and static SSH tools.

```bash
h=docs/testing/1.3.0/daemon/helpers
bash "$h/VBOX-013/build.sh" ../build-010
bash "$h/VBOX-010/run.sh" ../build-010 "$proof" "$stage" ghcr.io/nabedra/nca-sandbox:wp7-local
```

The [VBOX-013 driver](../VBOX-013/README.md) runs one controller with
the real network policy and KVM guests. The app runtime and ingress use
integration doubles. The loopback registry supplies Ubuntu by digest and
BusyBox by tag. Only the running controller copy uses the fixture's
release trust key. The client runs the unmodified Linux CLI in a debug
build over HTTPS with a private home directory. The VBOX-023 controller
gets 600 seconds for image conversion in this fixture.

OpenSSH reads the generated config with `-F` so it uses the test home.
Only the result of comparing session and host identities leaves memory.
The upload by scp and download by rsync use the same 1 MiB file.
The guest service echoes bytes on loopback. A separate admin session
keeps it alive through both controls. For each control the check times
SSH and command process exits and the first EOF or reset on the forwarded
socket. It attempts to reopen SSH, send bytes through the forwarder and
follow the original command's output by ID over HTTPS. The helper does
not drive VS Code or claim native macOS or Windows coverage.
