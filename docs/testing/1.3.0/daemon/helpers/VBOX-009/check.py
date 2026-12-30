"""One guest, one Chromium tab and one handover through `nca box screen`."""
from contextlib import suppress
from hashlib import sha256
from importlib.metadata import version
from io import BytesIO
import json
from pathlib import Path
import secrets
import sys
import time
import traceback

from PIL import Image
from playwright.sync_api import Error as BrowserError, TimeoutError as NotYet, sync_playwright

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(Path.cwd()), str(HERE.parents[5] / "sdk/python/src")]
from fixture import controller
from nabedra_container_apps import Cluster, ForbiddenError, NotFoundError
from nabedra_container_apps._sandboxes import Sandbox

FAILED = []
SAID = []
URL = "http://127.0.0.1:8137/fixture.html"


def record(stage, ok, **facts):
    print(json.dumps({"stage": stage, "ok": ok, **facts}))
    if not ok:
        FAILED.append(stage)


def report(stage, exc):
    frames = traceback.extract_tb(exc.__traceback__)
    reasons = ("sandbox network unavailable", "sandbox did not start", "no machine has room",
               "sandbox assignment ended", "timed out", "cannot start Chromium", "not ready",
               "Connection refused", "no sandbox controller", "sandbox engine stopped",
               "failed on display", "ECONNRESET", "ECONNREFUSED", "socket hang up")
    record(stage, False, error=type(exc).__name__, status=getattr(exc, "status", None),
           matches=[r for r in reasons if r in str(exc)],
           frames=[(Path(f.filename).name, f.lineno) for f in frames[-5:]])


def client(value):
    return Cluster("10.90.23.1:7400", api_key=value, timeout="600s")


def controls(admin, box):
    # Give the unrelated team full *knowledge* of the target so a failure
    # to list it cannot be confused with denial on the actual endpoints.
    info = admin._transport.request("GET", box._path)
    other = admin.tokens.create(scope="sandbox", labels={"team": "other"})
    try:
        with client(other.value) as team:
            target = Sandbox(team._transport, info)

            def tunnel(port):
                with team._transport.transfer("GET", target._path + "/connect",
                                              query={"port": port}, upgrade=True):
                    pass

            checks = {"view": target.screen.screenshot,
                      "drive": lambda: target.screen.click(320, 220),
                      "live viewer": lambda: tunnel(6080),
                      "CDP": lambda: tunnel(9222)}
            for name, attempt in checks.items():
                try:
                    attempt()
                except (ForbiddenError, NotFoundError) as error:
                    record("unrelated " + name, error.status in (403, 404), status=error.status)
                except Exception as error:
                    report("unrelated " + name, error)
                else:
                    record("unrelated " + name, False, accepted=True)
    finally:
        admin.tokens.revoke(other.id)


def screenshot(box, stage, rgb):
    data = box.screen.screenshot()
    with Image.open(BytesIO(data)) as png:
        image = png.convert("RGB")
        pixels = image.load()
        # Find a solid 100 x 60 marker on the X display, including the
        # window frame and toolbar. No assumption about browser chrome.
        for y in range(image.height - 59):
            for x in range(image.width - 99):
                if pixels[x, y] == rgb and image.crop((x, y, x + 100, y + 60)).getcolors(1) == [(6000, rgb)]:
                    record(stage, png.format == "PNG", size=image.size, rgb=rgb, marker=[x, y],
                           pixels=6000, bytes=len(data), sha256=sha256(data).hexdigest())
                    return x, y
    record(stage, False, marker="absent", size=image.size, sha256=sha256(data).hexdigest())
    raise ValueError("marker")


def rendered(page):
    page.evaluate("() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(() => done(true))))")


def desktop(box, context, page):
    page.bring_to_front()
    loads = []
    page.on("load", lambda: loads.append(True))
    response = page.goto(URL)
    session = page.evaluate("window.session")
    record("guest localhost", response.status == 200 and page.url == URL and bool(session),
           status=response.status, browser=context.browser.version)
    rendered(page)
    x, y = screenshot(box, "before", (215, 25, 131))
    box.screen.click(x + 190, y + 30)
    box.screen.type("violet")
    box.screen.key("Enter")
    box.screen.scroll(x + 150, y + 140, down=3)
    with suppress(Exception):
        page.wait_for_function("trace.wheel.length >= 3 && scrollY > 0", timeout=10000)
    events = page.evaluate("trace")
    result = page.locator("#result").inner_text()
    offset = page.evaluate("scrollY")
    record("screen events", events["click"] == events["enter"] == 1
           and events["typed"] == "violet" and result == "Result 17: violet"
           and len(events["wheel"]) == 3 and min(events["wheel"]) > 0 and offset > 0,
           events=events, result=result, offset=offset)
    return handover(box, context, page, loads)


def viewers(box):
    """noVNC sessions connected to the guest's display."""
    return int(box.run("ss -Htn state established '( sport = :5900 )' | wc -l").stdout)


def handover(box, context, page, loads):
    """Everything is observed before the page says "DONE". Give what is missing, if anything."""
    page.evaluate("mark => present(mark)", secrets.token_hex(8))
    # Control: a click by a script does not count.
    page.evaluate("document.querySelectorAll('#panel button').forEach(b => b.click())")
    tab = context.new_cdp_session(page)

    def look():
        state = page.evaluate("""() => ({session: window.session ?? null, mark: window.handover?.mark ?? null,
            url: location.href, started: performance.timeOrigin, handover: window.handover ?? null})""")
        given = state.pop("handover") or {"done": False, "asked": []}
        return state | {"tab": tab.send("Target.getTargetInfo")["targetInfo"]["targetId"]}, given

    before, given = look()
    record("scripted click", given["scripted"] == 8 and not given["done"], ignored=given["scripted"])
    watching = viewers(box)
    rendered(page)
    Path("challenge").touch()
    print("Handover ready", flush=True)
    deadline = time.monotonic() + 600
    try:
        while True:
            with suppress(NotYet):
                page.wait_for_function("window.handover?.done !== false", timeout=1000, polling=50)
                break
            if Path("skip").exists() or time.monotonic() >= deadline:
                return "nobody clicked the number in time"
        noticed = time.monotonic()
        after, given = look()
        last = given["asked"][-1] if given["done"] else {}
        record("handback", given["done"] and last["clicked"] == last["number"] and last["trusted"] is True
               and after == before and page in context.pages and len(loads) == 1,
               asked=given["asked"], same={k: after[k] == before[k] for k in before}, loads=len(loads),
               typed=page.evaluate("window.trace?.typed"))
        if not given["done"]:
            return "the page inside was loaded again before the number was clicked"
        screenshot(box, "after", (20, 140, 82))
        live = viewers(box)
        record("live viewer", watching == 0 and live >= 1, before=watching, at_handback=live)
        print("Handover observed in", round(time.monotonic() - noticed, 2), "s", flush=True)
    except BrowserError as error:
        report("handover", error)
        return "the browser inside was closed before the number was clicked and checked"
    with suppress(BrowserError):
        page.evaluate("release()")
    return None


def afterwards(box, page):
    """What the person closed. It is written down and changes nothing."""
    deadline = time.monotonic() + 30
    while viewers(box) and time.monotonic() < deadline:
        time.sleep(.5)
    try:
        inside = "open on the same page" if page.evaluate("window.handover?.done") else "open on another page"
    except BrowserError:
        inside = "closed"
    print("afterwards:", viewers(box), "viewers, the browser inside is", inside)


def verdict(missing):
    """One line for whoever started it. Only a run without the stand-in can say PASS."""
    problems = [missing] if missing else []
    if FAILED:
        problems.append("failed: " + ", ".join(FAILED))
    text = "NOT YET: " + "; ".join(problems) if problems else "PASS"
    by = Path("by").read_text().strip()
    SAID.append(text)
    if by != "person":
        text = f"REHEARSAL, {by}, no person: " + (text if problems else "it would have said PASS")
    print("VBOX-009", text, flush=True)


def main():
    print("playwright", version("playwright"), "pillow", version("pillow"))
    print("handover by", Path("by").read_text().strip())
    with controller() as key, client(key) as admin:
        files = {"/fixture/fixture.html": (HERE / "fixture.html").read_text()}
        with admin.sandboxes.create("desktop", cpu=2, memory="3Gi", disk="8Gi",
                                    internet=False, labels={"team": "owner"}, files=files,
                                    sleep_after=None) as box:
            print("guest", box.state)
            attempted_controls = False
            try:
                job = box.start("exec python3 -u -m http.server 8137 --bind 127.0.0.1 --directory /fixture")
                deadline = time.monotonic() + 60
                while "Serving HTTP" not in job.logs():
                    if time.monotonic() >= deadline:
                        raise TimeoutError()
                    time.sleep(.25)
                with box.browser() as endpoint, sync_playwright() as pw:
                    browser = pw.chromium.connect_over_cdp(endpoint.cdp_url, timeout=60000)
                    attempted_controls = True
                    controls(admin, box)
                    context = browser.contexts[0]
                    page = context.pages[0]
                    missing = desktop(box, context, page)
                    verdict(missing)
                    if not missing:
                        afterwards(box, page)
            finally:
                if not attempted_controls:
                    controls(admin, box)


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        report("check", error)
        if not SAID:
            verdict("the check stopped before the handover ended")
        sys.exit(1)
    sys.exit(SAID != ["PASS"])
