# VCTL-005 · PASS

One run from `5605827d7c9607baeb2795aa096f4023aebab52b`. The unmodified 1.2.10
candidate from `4c64ad672dce39abd0e96927d9e016423feb1530` had SHA-256
`037b43fba29886fd032efb5bf7fd10e621919975d67ced71240a69ce9fdd99fc`.
The daemon trees match. WSL Ubuntu and Docker 29.1.3 ran ten isolated systemd
machines, each with two CPUs and 3 GiB. Load was 2.67 at the timed start.

The 1.2.9 fixture used `9b9af56dcc2ab082b7a1e5f7bcb6ac495d28cf26` with
the VUPD-002 daily interval shortened to 60 seconds. Only the fixture trusted
the temporary signing key. Its installed SHA-256 was
`0327fc443c565d149f39b062a0417d2249e2f3e4ae10838f66ec84e80d825b6a`.
The registry, signed HTTPS release source and one simulated metadata zone ran
locally. A preparation wait for the driver ended before the timed lock.

| Observation | Result |
| --- | --- |
| Scheduled update | After enabling automatic checks the next check was due in 50.184 s. It ran 0.929 s after that deadline and fetched the manifest and signature. B, C, A and D downloaded the candidate. All four installed hashes matched after 67.818 s from enabling the policy. No manual start. |
| Mixed versions | B on 1.2.10 refused an owner auto invitation with exit 1 and required a completed update while A, C and D still ran 1.2.9. |
| Unchanged state | Same cluster and four machine IDs. A, B and C retained the votes and controller roles, D stayed worker-only. Both ready pods kept their IDs and generation 1. The 1.2.9 CLI then wrote a label on D and the new API read it back. |
| Traffic | All 68 one-second GETs through A returned HTTP 200 and the expected body. Seven distinct app deploys started ten seconds apart and reached Ready in 0.352–5.474 s, within 90 s. |
| Previous invitations | A 1.2.9 worker grant joined E as worker and an explicit controller grant joined F as controller. G ran a separate 1.2.9 generated bootstrap script unchanged with the candidate preinstalled and joined as worker. |
| New invitations | The upgraded owner's default issued a worker-only grant. An explicit auto invitation joined H as a worker eligible for promotion with no vote. |
| Restore controls | The 1,101,888-byte backup contained one active, unused auto grant and one unbound controller reservation. With A–H paused, I restored using a separately pinned authority. The cluster ID matched and both counts dropped to zero. I refused the stale reservation as unavailable and J rejected the restored peer's changed certificate authority with the old grant. Both commands exited 1. |

[Events and timings](assets/VCTL-005/events.jsonl) ·
[Release manifest](assets/VCTL-005/release.json) ·
[Environment and binary hashes](assets/VCTL-005/environment.txt)

To repeat in a private Linux clone with the local images in the [driver](../../helpers/VCTL-005/run.sh)
and Cargo dependencies cached, use a temporary source copy for the interval fixture.

```sh
set -eu
export CARGO_TARGET_DIR="$HOME/.cache/nabedra-pr1-target" CARGO_PROFILE_DEV_DEBUG=0
work=$(mktemp -d)
git archive 9b9af56dc daemon .cargo rust-toolchain.toml LICENSE README.md | tar -xf - -C "$work"
patch -s -d "$work" -p1 < docs/testing/1.2.4/daemon/helpers/VUPD-002/interval60.patch
(cd "$work/daemon" && cargo build --offline --locked --bin nca)
cp "$CARGO_TARGET_DIR/debug/nca" "$work/daily"
(cd daemon && cargo build --offline --locked --bin nca)
cp "$CARGO_TARGET_DIR/debug/nca" "$work/candidate"
bash docs/testing/1.2.10/daemon/helpers/VCTL-005/run.sh "$work/daily" "$work/candidate" "$work/results"
```
