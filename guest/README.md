# Guest runtime

On x86_64 Linux with Docker, curl, patch, musl-tools and the repository Rust toolchain, run

```sh
rustup target add x86_64-unknown-linux-musl
JOBS=4 scripts/sandbox/build-runtime /tmp/nca-runtime
```

The output directory must be empty. The release builder signs the archive containing
`cloud-hypervisor`, `ch-remote`, `vmlinux`, `tools.ext4` and `NOTICE`. Source hashes
are in the build script. The isolated builder uses a pinned Alpine image and package
versions. A missing package version fails the build. Refresh the pins together.

## Host memory and restore

Guest RAM, placement and quotas use the requested bytes. The engine's systemd
unit also pays for its own working memory, vCPU threads and host page tables.
On boot, restore and live growth, its hard limit is guest RAM plus the smaller
of these allowances, rounded down to a 4 KiB page.

- 32 MiB plus 1 MiB per vCPU plus 1/128 of guest RAM
- 5% of guest RAM

For example, one vCPU with 2 GiB of RAM has a 49 MiB allowance. Swap stays
disabled. The combined allowances fit inside the proportional part of the
default machine reserve, even with many small guests. A custom lower reserve
must leave room for the engines as well as the OS and daemon. A unit that
exceeds its limit can still be killed by the host.

The engine builds offline from the verified Cloud Hypervisor v55.0 source
archive. The `-nca-cow` build maps saved base RAM privately from the read-only
checkpoint. Each VM gets its own changed pages. The separate, empty virtio-mem
region stays anonymous so the VM can still grow.

A snapshot holds only the memory that has a page on the host, so it takes the
time of the memory in use, not of the VM's size. The rest stays a hole in the
file and reads as zero. The engine writes all of a VM that maps its checkpoint
and has grown since: a missing page there still reads from the checkpoint.

After memory growth, or with a stock v55 engine on a resizable VM, restore
uses the kernel's demand pager. It needs a working `/dev/userfaultfd` and a
device-capable host `/dev`, or a host that already allows unprivileged
`userfaultfd`. The daemon binds a private device into the engine's jail.
It leaves the host device permissions and kernel settings alone. A new
sleep or fork may wait for the background page load to finish.
Only a CPU or snapshot compatibility failure permits waking from disk.
Forks require a successful memory restore.

The kernel starts with `root=/dev/vdb ro rootfstype=ext4 rootwait init=/nca-guest net.ifnames=0`.
Attach the owner's writable raw ext4 volume first, and attach `tools.ext4` read-only
second. The guest pivots to the first volume and leaves the tools at `/.nca`.
It runs the image's systemd as PID 1 if present, or reaps orphaned processes itself.
The static OpenSSH binaries in `/.nca/bin` are for per-session use. No SSH listener
or prebuilt keys are installed. A shell is available even on a minimal image.

## Guest protocol v1

The host opens one connection per request to vsock port 7401. After the engine's
`CONNECT 7401\n` handshake, each frame is a big-endian unsigned 32-bit length followed
by that many bytes of UTF-8 JSON, from 1 through 65,536. Version and operation
are mandatory. Unknown request fields are rejected. Only host CID 2 is accepted.

```json
{"v":1,"op":"configure","id":"sb_0123456789ab","hostname":"build","ip":"10.0.0.2","prefix":24,"gateway":"10.0.0.1","dns":["10.0.0.1"],"mtu":1500,"env":{}}
{"v":1,"op":"ready"}
```

Configure before the first command. Omit all network fields for a guest with only
loopback. An optional environment map supplies defaults for commands. Ready means
commands are available while system services may still be starting.

```json
{"v":1,"op":"exec","argv":["/bin/sh","-c","printf ok"],"cwd":"/"}
{"v":1,"op":"stdout","data":"b2s="}
{"v":1,"op":"exit","code":0}
```

Output frames use standard padded Base64 with `stdout` or `stderr`. A signal produces
exit status 128 plus its number. A disconnected command continues draining its pipes.
`sync` returns `synced` after syncing filesystems. After the engine exposes new capacity,
`resize` brings CPUs online and grows ext4 to the device size, then returns `resized`.
Memory comes online through the kernel. Errors use `op=error` with a `message` string.

### Commands and files

Every frame below carries `"v":1` and `"op"` with the indicated name. A question
mark means optional. Timestamps are Unix milliseconds. Byte fields use padded
standard Base64 with 1 to 32,768 decoded bytes per frame. A body is zero or more
`data{data}` frames followed by `done{}`. The sender must finish a body before
expecting a reply. An `error{message}` replaces any reply and ends the exchange.
Treat guest errors as untrusted. The literal `python3 unavailable` means the
image needs Python 3 installed.

| Request | Reply in order |
|---|---|
| `start{command?,cwd?,timeout?,background?,shell?,python?}` | `started{id}` |
| `commands{}` | Zero or more `command{id,command,background,at,first,next,exit_code,timed_out}`, then `done{}` |
| `output{id,from?,follow?,tail?}` | Zero or more `chunk{stream,data,offset,at}`, zero or more `result{data}`, then `end{next,exit_code,timed_out}` |
| `input{id,data}` or `stop{id}` | `done{}` |
| `put{path,tar?}` followed by a body | `done{}` |
| `get{path,tar?}` | `file{tar}` followed by a body |
| `edit{path,old?,new?}` | `done{}` |
| `files{path}` | Zero or more `entry{name,directory,size}`, then `done{}` |
| `activity{}` | `active{commands,connections}` |
| `connect{port}` | `ready{}` then unframed duplex TCP bytes |
| `ssh{}` | `ready{}` then one built-in SSH session as described below |

Omit `command` to send UTF-8 code as a body. Omit both `old` and `new` to send a
UTF-8 JSON object containing these two strings as a body. The limit for each such
body is 16 MiB. File bodies stream without that limit. An edit requires exactly
one occurrence of a nonempty string. Files use absolute paths. For directories
set `tar:true` and send or receive uncompressed tar with relative names and
only regular files and directories. A get without `tar` infers the type.

Commands start in `/` by default. Supply `timeout` in milliseconds to terminate
the process group. `background:true` allows input. A string `shell` selects
a persistent shell by session ID. `python:true` selects the guest's shared
Python interpreter. These three modes are mutually exclusive. Sessions keep
their working directory between calls. List entries show the first 4096 bytes
of each command, rounded down to a character boundary. A running command has
`exit_code:null`. `timed_out` is a boolean.

Offsets count raw bytes of stdout and stderr together. The retained interval
is `[first,next)` with up to 16 MiB per command. Read from `from` (default zero)
or give `tail` in lines. If data has expired, the first chunk's offset advances
to the oldest available byte. A `chunk` carries a starting offset and stream
`stdout` or `stderr`. Set `follow:true` to wait for further chunks until exit.
For completed Python commands, concatenate decoded result bytes separately to
get UTF-8 JSON `{"value":42,"images":["…"],"error":null}`. Images are Base64 PNGs
and errors are tracebacks. A Python result can be up to 16 MiB.

Activity counts running foreground commands and open tunnels. A TCP tunnel dials
only guest IPv4 loopback on a nonzero TCP port. After `ready`, failures close
the stream without writing any more JSON.

The CLI requests `connect?port=22&ssh=true` to use the tools disk's `sshd -i`.
The guest sends its 32-byte Ed25519 public key and receives the 65-byte
uncompressed P-256 public key for this connection. The proxy pins the host key
for OpenSSH. The guest authorizes just this session key. During login each
guest-to-client chunk has a big-endian unsigned 16-bit byte count. A zero
count after authentication lets the proxy remove its temporary identity and
switch to raw bytes. Client-to-guest SSH bytes are raw throughout. Neither
side opens a listener. Omitting `ssh=true` still connects to the image's own
TCP service on that port.
