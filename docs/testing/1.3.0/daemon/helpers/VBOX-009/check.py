"""One guest, one Chromium tab and an optional interactive viewer."""
from contextlib import suppress
from hashlib import sha256
from importlib.metadata import version
from io import BytesIO
import json
from pathlib import Path
import sys
import time
import traceback

from PIL import Image
from playwright.sync_api import sync_playwright

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(Path.cwd()), str(HERE.parents[5] / "sdk/python/src")]
from fixture import controller
from nabedra_container_apps import Cluster, ForbiddenError, NotFoundError
from nabedra_container_apps._sandboxes import Sandbox

FAILED = []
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


def desktop(box, browser):
    context = browser.contexts[0]
    page = context.pages[0]
    page.bring_to_front()
    loads = []
    page.on("load", lambda: loads.append(True))
    response = page.goto(URL)
    session = page.evaluate("window.session")
    record("guest localhost", response.status == 200 and page.url == URL and bool(session),
           status=response.status, browser=browser.version)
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
    page.evaluate("present()")
    rendered(page)
    Path("challenge").touch()
    print("Human handover ready")
    deadline = time.monotonic() + 600
    while not Path("closed").exists():
        if Path("skip").exists() or time.monotonic() >= deadline:
            print("No live handover observed")
            return False
        page.wait_for_timeout(500)
    completed = page.evaluate("trace.complete === true")
    same = page in context.pages and session == page.evaluate("window.session") and page.url == URL
    record("handback", completed and same and len(loads) == 1,
           completed=completed, same_tab_and_document=same, loads=len(loads))
    rendered(page)
    screenshot(box, "after", (20, 140, 82))
    return True


def main():
    print("playwright", version("playwright"), "pillow", version("pillow"))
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
                    return desktop(box, browser)
            finally:
                if not attempted_controls:
                    controls(admin, box)


if __name__ == "__main__":
    try:
        complete = main()
    except Exception as error:
        report("check", error)
        sys.exit(1)
    if FAILED:
        sys.exit(1)
    print("VBOX-009", "PASS" if complete else "PARTIAL_PASS")
