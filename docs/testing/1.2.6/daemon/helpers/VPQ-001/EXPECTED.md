# VPQ-001: what is expected, fixed before the first counted run

Record: `docs/testing/1.2.6/daemon/rubrics/quantum.csv`, VPQ-001. Readings: `docs/testing/1.2.6/READINGS.md`.

## How it runs

`aws.sh` on one test machine. Machines are the containers of the 1.2.4 update fixture (systemd, their own
Docker) on one Docker network. `tcpdump` records every TCP packet of that network's bridge from before the
network has a machine until the end, so every connection is seen from its first packet. Two clusters side by
side:

- **control**: 3 controllers of the release before (1.2.5 at `5deee38c`), never updated.
- **product**: 3 controllers of 1.2.5 that update themselves to the product from a local source of releases
  signed with a test key, then a fourth machine (worker) joins, gets a pod (app `extra`, placed there by a machine label and granted `connects_to`
  `probe`: a machine has WireGuard peers only for the apps its pods reach) and leaves.

Three machines, one ingress: the machine `nca setup` ran on. App `probe` has one pod on each machine
(checked). App `web` has the route `q.test` with `https="internal"`.

`tlsread.py` reads the capture. It lists every TCP connection with what became of it
(`connections-*.tsv`), none left out. At the start of each run it has to show the three handshakes whose
outcome is known (x25519; X25519MLKEM768; X25519MLKEM768 after a retry), else (1) and (2) are not observed.

## Sentence by sentence

| | Observed | True when | Not observed when |
|---|---|---|---|
| (1) | Every connection to a machine from a machine, or from `nca` on a host that is no machine, where both ends run the product at that moment (a machine from the first start of its new daemon; the fourth machine and the CLI host always) | Every ServerHello chose `0x11ec`, and no ClientHello without an answer lacked it. Plain HTTP between machines (port 80) is no TLS handshake and not counted. After the phases every daemon is restarted one by one, so that new connections of each exist | No handshake from or to one of m1 to m3, none of the joining machine, none of `nca`; a connection begun before the capture, or unreadable, between these ends; packets dropped by the kernel |
| (2) | `openssl s_client` of OpenSSL 3.5 or newer, headless Chromium (a current browser: its own key shares, printed), and `openssl s_client -groups X25519`, each to port 443 of the ingress, after the machine's `ingress.json` says `ours` (the product's own ingress, not Caddy) | ServerHello `0x11ec` for the first two, and all three got the app's page | A client made no handshake that the capture shows, or the ingress did not become ours within 600 s |
| (3) | To port 7400 of each of the 3 machines, with X25519 only: naming `nca-peer`; presenting m2's certificate without a name; both. Each beside the same offer with X25519MLKEM768 | No X25519 offer got an HTTP answer, and each was refused in the handshake: a TLS alert, or the connection closed with no byte back | An offer got neither, or the offer with X25519MLKEM768 was not answered (then the refusal says nothing) |
| (4) | `wg show nca-wg preshared-keys` on every machine, mapped to machines by their public keys; then the latest handshakes | Every peer has a key, both ends of a pair the same, 3 pairs 3 different keys (6 and 6 with the fourth), and every pair made a handshake after it had its key (a key that differs can't). Reported beside it: on how many pairs the key is the one this check derives itself | The keys could not be read |
| (5) | Secrets: the preshared keys of all pairs, derived by the check itself as HKDF-SHA256(empty salt, the cluster's secret, "nca wireguard pair 1" ‖ `pair_secret.id` ‖ lower machine ID ‖ higher machine ID, IDs as big-endian u64), and the secret, which the check opens from `pair_secret.sealed` (nonce ‖ AES-256-GCM) with the data key of m1 (base64 in `local.db`). Searched as raw bytes, hex, base64 (both alphabets) and a JSON list of numbers: journals of all machines, events (both), logs and inspect of every container, output of `nca`, every read of the API, some errors, a backup, and every file under `/var/lib/nca`, `/etc/nca`, `/var/lib/nca-ingress`, `/run/nca-ingress` and `/var/log` of each machine, the databases also value by value | No hit, except a machine's own pair keys in its own `local.db` (its view). Each of m1 to m3 has its own keys there: that shows the search can read the view | The cluster's secret could not be opened, `wg` shows a key that is not the derived one (then the search may miss the real ones), or a machine's `local.db` shows none of its own keys (then its form is unknown) |
| (6) | Three TCP connections between pods, one over every pair (m1 to m2, m2 to m3, m3 to m1), a numbered message every 100 ms, open from before the update until after the fourth machine left | Each is the same connection at the end, every message came back once and in order, at 9 or more a second. The longest gap between echoes is reported; the row sets no bound | The update, the switching on (keys everywhere and a handshake with them), the join or the leave did not happen |
| (7) | The source is closed for the leader, which downloads last: two machines move, it stays on 1.2.5 and the update stops. Then from each machine: `nca machines`, a secret written and read by all, TCP to port 7400 of the others, a connection from its pod to the other two pods, and the open connections go on | All of it works while one machine is on 1.2.5 | Not exactly one machine stayed on 1.2.5 |

## Negative control

The control cluster must give `FAIL (1)` and `FAIL (4)`, and its three connections must live, without a
lost message, through 10 minutes in which nothing is done (`PASS (quiet)`). Its other sentences are printed
and not judged.

The exit code is 0 only when all seven sentences are PASS and the control is as above.

## Attempts

The counted run is one run of `aws.sh` on the commit that ships. Runs while 1.2.6 did not exist, and the smoke
run (`helpers/SMOKEVPQ-1`, which judges nothing), count for nothing.

## Readings of this check

| Texts | Reading checked |
|---|---|
| Record: "Every TLS handshake between machines" and "A cluster updates from 1.2.5" | A handshake with a 1.2.5 end can't choose the new group. (1) covers every handshake whose two ends run the product; the others are listed |
| Record (1) "from `nca`" | The product's `nca` on a host that is no machine, with a context to each controller. The SDK of the fixture (OpenSSL 3.0) is listed and not judged |
| Record (2) "one with a current browser's key share order" | Chromium itself, so the order is a browser's and not copied by hand |
| Record (6) "A TCP connection between two pods" | One over each of the three pairs: any of them breaking is a failure |
