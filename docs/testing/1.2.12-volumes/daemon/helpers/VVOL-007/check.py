"""VVOL-007: an app waits for a volume that cannot be mounted, and says why. python3 check.py BINARY OUT [--control]"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "shared"))
from kit import disk, folder, main, say, until  # noqa: E402

SENTENCES = {
    "1": "For 120 s no container of the app runs and the folder under the mount holds no file",
    "2": "From 45 s on `nca` shows the pod as pending with the volume and the cause, never as ready or failed",
    "3": "Ready by itself at most 150 s after the volume is back",
    "4": "That start has every earlier line and the file",
}
FAULT = 120
SOON = 10  # The container is killed at most this long after the app is ready again from the case before. A daemon that still
#            counts the failed starts of that case would wait minutes with the next one.


def case(kit, app, how, control, back_at=None):
    """Returns the moment the app was ready again, or None. `back_at` is that of the case before."""
    what = f"{'disk missing' if app == 'disk' else 'folder refused'}, {how}"
    volume, = kit.volumes(app)
    external = volume.get("external_id") or ""

    def broken():
        if app == "disk":
            kit.lost = kit.attached.pop(external)
            kit.attach()
        else:
            kit.server("refuses")

    if how == "machine restarted":
        kit.power("stop")
        mark = kit.mark()
        broken()
        _, since = kit.boot()
    else:
        cid = kit.of(app)[0][0]
        kit.m("umount", "-l", kit.folder_of(volume))
        broken()
        kit.m("docker", "kill", cid)
        since = time.time()
        if back_at:  # without it the app did not come back in time, and (3) of the case before says so
            say(f"{what}: killed {since - back_at:.1f} s after the app was ready again")
            if since - back_at > SOON:
                raise RuntimeError(f"killed later than {SOON} s after the case before: this run does not try the case")
        time.sleep(0.5)
        mark = kit.mark()
        # the daemon may have started it before this line: `after` below would miss that, `running` would not
    ran, seen, cli = set(), [], ""
    while time.time() < since + FAULT:
        ran |= {n for n in kit.running().values() if n.startswith(f"nca-{app}-main-")}
        for p in kit.pods(app):
            seen.append((time.time() - since, p["state"], p["ready"], p.get("message") or ""))
        if not cli and time.time() > since + 60:
            cli = kit.m("nca", "app", "pods", app, check=False)
        time.sleep(1)
    starts = kit.after(mark, app)
    files = kit.beneath()
    kit.check("1", f"{what}: nothing runs", not ran and not starts and not files,
              f"containers {sorted(ran)}, {len(starts)} starts {[s.fs for s in starts]}, {files} files under the mounts")
    late = [s for s in seen if s[0] >= 45]
    cause = (external,) if app == "disk" else ("denied", "not permitted", "No such file", "mount")
    named = lambda text: volume["name"] in text and any(c in text for c in cause)  # noqa: E731
    odd = [s for s in late if s[1] != "pending" or s[2] or not named(s[3])]
    first = next((t for t, state, _, text in seen if state == "pending" and named(text)), None)
    kit.check("2", f"{what}: pending with the cause", late and not odd, f"from {first and round(first, 1)} s: {(odd or late or [None])[-1]}")
    kit.check("2", f"{what}: `nca app pods` shows it", named(" ".join(cli.split())) and "pending" in cli, cli[-330:].replace("\n", " / "))
    back = time.time()
    if app == "disk":
        kit.attached[external] = kit.lost
        kit.attach()
    else:
        kit.server("answers")
    took = kit.wait_ready([app], 240, back)[app]
    kit.check("3", f"{what}: ready by itself", took is not None and took <= 150, took and f"{took:.1f} s")
    until("its start line", lambda: kit.after(mark, app), 20)
    starts = kit.after(mark, app)
    bad = [b for b in (kit.good(s, mark) for s in starts) if b]
    kit.check("4", f"{what}: everything is there", starts and not bad, "; ".join(bad) or [f"{s.fs} {s.lines} lines" for s in starts])
    return None if took is None else back + took


def run(kit, control):
    kit.deploy(kit.writer("disk", {"/data": disk("data")}), kit.writer("folder", {"/shared": folder("shared")}))
    say("ready", kit.wait_ready(["disk", "folder"], 120))
    until("both files made", lambda: len(kit.made) == 2, 60)
    time.sleep(8)
    if control:
        case(kit, "disk", "machine restarted", control)
        return
    for app in ("disk", "folder"):
        case(kit, app, "container killed", control, case(kit, app, "machine restarted", control))


if __name__ == "__main__":
    main(run, SENTENCES, ("1",), 1, "v007")
