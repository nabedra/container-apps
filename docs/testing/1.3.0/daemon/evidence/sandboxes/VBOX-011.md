# VBOX-011 · PASS

On 2026-12-29 one fresh MCP client repaired the app and a second client
bound to the original sandbox passed all five denials. One run at
`b763df28d829ac6aea805756c06c1c5197fa1e94`.

[Commands and fixture](../../helpers/VBOX-011/README.md) ·
[Sanitized output and SHA-256 hashes](assets/VBOX-011/run.txt)

- With the default local socket unavailable, `nca --context agent mcp`
  reached the selected cluster. The fresh client listed exactly
  `create fork remove run python read write edit screen url`.
  Only those tools operated on sandboxes.
- Create ran setup to clone a local Git fixture and install its npm
  dependency offline. The basket and empty-basket tests both failed
  with process exit 1. The client read `app.js` and changed the one
  `price + count` to `price * count`. The same two tests passed with exit 0.
- The fixture uploaded the `*.links.test` leaf, its root and the matching
  private key. Strict HTTPS at `shop-8111.links.test` verified the exact
  uploaded leaf. The local DNS servers ran without a challenge block.
  The address resolved, but this run did not probe challenge DNS or
  simulate its loss. A 303 removed the query
  and set a secure cookie. The cookie alone returned 200 and
  `<h1>Total 42</h1>`. A fresh visitor without the link got 404.
  Python returned 42. The screenshot was a 5,904-byte 1280 × 800 PNG
  with valid checksums and a readable image stream.
- The client wrote and read an original marker. A distinct fork inherited
  it. After the client changed the fork's marker, a new session started
  with `--box shop` read the original marker through `run`. It listed
  eight tools. Direct create and fork calls returned -32602. Read, write
  and remove targeting the fork each rejected the sandbox name.
  The unrestricted client confirmed the fork still held the second marker,
  removed it and saw `not_found` on read.

One WSL Ubuntu host had 16 logical CPUs, 23 GiB RAM, Linux 6.18.58.1,
systemd 259, Docker 29.1.3 and a private 40 GiB XFS volume. Initial
controller load was 5.41. Each KVM guest used one CPU, 2 GiB RAM and an
8 GiB disk. The private release used the restored runtime from `b27530db2`.
The running CLI and ingress SHA-256 was
`d0f447fe38f5ef7d0a5955db085b7b940722597fa7c99cf23d8385fc920d5519`.
The log labels the running controller `host` and the guest `-`.
The fixture used a local certificate authority and the app runtime double.
Cleanup left no sandbox services, namespaces, registry, ingress or mounts.
