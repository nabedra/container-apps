"""An automated stand-in for the person, for rehearsals only. It never proves the handover by a person.

It opens the address of `nca box screen` in its own browser, reads the number from the picture and uses mouse and
keyboard on the live screen. It has no connection to the guest or to its browser.
"""
from io import BytesIO
import socket
import subprocess
import sys
import time

from PIL import Image, ImageChops, ImageStat
from playwright.sync_api import Error, sync_playwright

PINK, GREEN, BLUE = (215, 25, 131), (20, 140, 82), (27, 79, 156)
# Offsets from the marker's corner, as in fixture.html.
NUMBER, ROW = (880, 150), 340


def button(i):
    return 30 + (i - 1) * 130, ROW


class Viewer:
    def __init__(self, page):
        self.page = page
        self.corner = None

    def picture(self):
        with Image.open(BytesIO(self.page.screenshot())) as png:
            return png.convert("RGB")

    def shows(self, color, at):
        """Whether the picture has this color there. The live screen is compressed, so nearly is enough."""
        image = self.picture()
        x, y = self.corner[0] + at[0], self.corner[1] + at[1]
        return max(abs(a - b) for a, b in zip(image.getpixel((x, y)), color)) < 25

    def until(self, what, condition, seconds=60):
        deadline = time.monotonic() + seconds
        while not condition():
            if time.monotonic() > deadline:
                sys.exit(f"stand-in: the live screen never showed {what}")
            time.sleep(.2)

    def find(self):
        """Look for the pink marker, 100 x 60."""
        image = self.picture()
        near = ImageChops.difference(image, Image.new("RGB", image.size, PINK)).convert("L").point(
            lambda v: 255 if v < 12 else 0)
        box = near.getbbox()
        if box and abs(box[2] - box[0] - 100) < 6 and abs(box[3] - box[1] - 60) < 6:
            self.corner = box[:2]
        return self.corner is not None

    def read(self):
        """Compare the number asked for with the eight buttons, give or take two pixels."""
        image = self.picture()

        def cell(at, down=0):
            x, y = self.corner[0] + at[0], self.corner[1] + at[1] + down
            return image.crop((x + 15, y + 12, x + 85, y + 78)).convert("L")

        wanted = cell(NUMBER)
        scores = sorted((min(ImageStat.Stat(ImageChops.difference(wanted, cell(button(i), down))).mean[0]
                             for down in range(-2, 3)), i) for i in range(1, 9))
        if scores[0][0] * 2 > scores[1][0]:
            sys.exit(f"stand-in: the number is not readable {scores[:2]}")
        return scores[0][1]

    def click(self, at):
        self.page.mouse.move(self.corner[0] + at[0] - 5, self.corner[1] + at[1] - 5, steps=5)
        self.page.mouse.click(self.corner[0] + at[0], self.corner[1] + at[1], delay=60)

    def press(self, i):
        x, y = button(i)
        self.click((x + 50, y + 70))


def rehearse(page, url, mode):
    page.goto(url)
    page.wait_for_function("document.documentElement.classList.contains('noVNC_connected')", timeout=60000)
    screen = Viewer(page)
    screen.until("the page", screen.find)
    screen.until("the challenge", lambda: screen.shows(BLUE, (10, 140)))
    time.sleep(1)
    if mode == "reload":
        page.keyboard.press("F5")
        print("stand-in: reloaded the page inside", flush=True)
        time.sleep(3)
        return
    if mode == "tab":
        screen.click((300, 26))
        page.keyboard.type(" by hand", delay=40)
        wrong = screen.read() % 8 + 1
        screen.press(wrong)
        print("stand-in: typed in the field and clicked a wrong number", flush=True)
        time.sleep(2)
    number = screen.read()
    screen.press(number)
    print("stand-in: read and clicked", number, flush=True)
    screen.until("the end", lambda: screen.shows(GREEN, (1090, 140)))
    if mode == "close":
        # What went wrong with the person: closing the browser inside instead of the viewer tab.
        page.keyboard.press("Control+w")
        screen.until("an empty desktop", lambda: not screen.shows(GREEN, (1090, 140)))
        print("stand-in: closed the browser inside the sandbox", flush=True)
        time.sleep(2)


def main():
    image, mode = sys.argv[1:]
    url = sys.stdin.readline().strip()
    with socket.create_server(("127.0.0.1", 0)) as free:
        port = free.getsockname()[1]
    name = f"vbox009-standin-{port}"
    subprocess.run(["docker", "run", "--pull=never", "--rm", "-d", "--name", name, "--network", "host", "--shm-size=512m",
                    "--user", "dev", "--entrypoint", "/usr/bin/chromium", image, "--headless=new", "--no-sandbox",
                    "--disable-gpu", "--user-data-dir=/tmp/viewer", "--remote-debugging-address=127.0.0.1",
                    f"--remote-debugging-port={port}", "about:blank"], check=True, stdout=subprocess.DEVNULL)
    try:
        with sync_playwright() as pw:
            for _ in range(60):
                try:
                    browser = pw.chromium.connect_over_cdp(f"http://127.0.0.1:{port}")
                    break
                except Exception:
                    time.sleep(.5)
            page = browser.new_context(viewport={"width": 1400, "height": 900}).new_page()
            try:
                rehearse(page, url, mode)
            except Error as error:
                sys.exit("stand-in: " + str(error).replace(url, "(address)")[:600])
            page.close()
            print("stand-in: closed the viewer tab", flush=True)
    finally:
        subprocess.run(["docker", "rm", "-f", name], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


if __name__ == "__main__":
    main()
