#!/usr/bin/env python3
"""Show the miner's status on a small screen on the Pi.

Standard library only, Python 3.9+, like miner.py. No desktop and no web
browser: we draw straight into the "framebuffer". That is a file like
/dev/fb1, and every few bytes in it are the color of one pixel. It costs
almost no CPU, so the Pi can keep mining.

  python3 screen.py --find          say which screen we would use
  python3 screen.py --pool SERVER:3333

miner.py writes its numbers to a small file every 5 seconds. We read that
file, so the screen keeps working when the miner stops, and says so. It also
works before the Pi is a rig: then it shows the address and "NOT SET UP YET".
install.sh sets this up as a service when it finds a screen.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import signal
import socket
import struct
import sys
import time
import urllib.request

GRAPHICS_DIR = "/sys/class/graphics"
STATUS_FILE = "/run/classcoin-miner/status.json"
MINER_SERVICE = "/etc/systemd/system/classcoin-miner.service"   # there = this Pi is a rig
STALE_SECONDS = 60          # no news from the miner for this long = it stopped
REDRAW_SECONDS = 1
SKIN_SECONDS = 60           # ask the server for its name and colors this often
RETRY_SECONDS = 10          # ... and this often until it answers and we are a rig
BLOCK_PARTY_SECONDS = 15    # show "BLOCK FOUND!" this long
HISTORY = 60                # speed bars: one every 5 seconds, so 5 minutes
MAX_FILE_BYTES = 20_000

# Names of the Pi's own HDMI output. Any other name is an add-on screen.
HDMI_NAMES = ("vc4", "bcm2708", "simple", "rpi", "v3d")

# Used until the server answers. The server's skin replaces them.
SKIN = {"resource": "ClassCoin", "producing": "mining", "flags": "flags",
        "accent": "#f5b301", "accent_text": "#000000",
        "panel": "#1a2129", "background": "#0f1419"}
TEXT = (235, 240, 245)
DIM = (140, 152, 165)
BAD = (230, 80, 70)
WAITING = ("NOT SET UP YET", "CONNECTING")     # titles that are not an error

# The classic 5x7 LCD letters, from space to ~. Each letter is 5 columns.
# Each column is one byte: the lowest bit is the top pixel.
FONT = bytes.fromhex(
    "0000000000 00005f0000 0007000700 147f147f14 242a7f2a12 2313086462 3649562050 0008070300"
    "001c224100 0041221c00 2a1c7f1c2a 08083e0808 0080703000 0808080808 0000606000 2010080402"
    "3e5149453e 00427f4000 7249494946 2141494d33 1814127f10 2745454539 3c4a494931 4121110907"
    "3649494936 464949291e 0000140000 0040340000 0008142241 1414141414 0041221408 0201590906"
    "3e415d594e 7c1211127c 7f49494936 3e41414122 7f4141413e 7f49494941 7f09090901 3e41415173"
    "7f0808087f 00417f4100 2040413f01 7f08142241 7f40404040 7f021c027f 7f0408107f 3e4141413e"
    "7f09090906 3e4151215e 7f09192946 2649494932 03017f0103 3f4040403f 1f2040201f 3f4038403f"
    "6314081463 0304780403 6159494d43 007f414141 0204081020 004141417f 0402010204 4040404040"
    "0003070800 2054547840 7f28444438 3844444428 384444287f 3854545418 00087e0902 18a4a49c78"
    "7f08040478 00447d4000 2040403d00 7f10284400 00417f4000 7c04780478 7c08040478 3844444438"
    "fc18242418 18242418fc 7c08040408 4854545424 04043f4424 3c4040207c 1c2040201c 3c4030403c"
    "4428102844 4c9090907c 4464544c44 0008364100 0000770000 0041360800 0201020402")
LETTER_W = 6                # 5 columns and a gap
LETTER_H = 8


# ====================================================================
# Finding the screen
# ====================================================================

def read_text(path: str) -> str:
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read(MAX_FILE_BYTES).strip()
    except OSError:
        return ""


def framebuffers(folder: str = GRAPHICS_DIR) -> list:
    """Every framebuffer as (number, driver name), lowest number first."""
    found = []
    try:
        names = os.listdir(folder)
    except OSError:
        return []
    for name in names:
        if name.startswith("fb") and name[2:].isdigit():
            found.append((int(name[2:]), read_text(os.path.join(folder, name, "name"))))
    return sorted(found)


def is_hdmi(name: str) -> bool:
    return name.lower().replace(" ", "").startswith(HDMI_NAMES)


def lcd_show_marker(homes: str = "/home", root: str = "/root") -> str:
    """goodtft's LCD-show leaves a note, like "gpio:resistance:mhs35:90:480:320"."""
    folders = [root]
    try:
        folders += [os.path.join(homes, name) for name in sorted(os.listdir(homes))]
    except OSError:
        pass
    for folder in folders:
        text = read_text(os.path.join(folder, "LCD-show", ".have_installed"))
        if text:
            return text
    return ""


def find_kind(boards: list, marker: str) -> str:
    """"panel" = a small screen on the pins, "hdmi" = an LCD-show HDMI screen, "" = none."""
    for _number, name in boards:
        if name and not is_hdmi(name):
            return "panel"
    if marker.startswith("hdmi") and boards:
        return "hdmi"
    return ""


def fbcp_running(proc: str = "/proc") -> bool:
    """fbcp copies the HDMI picture onto the small screen, many times a second."""
    try:
        pids = [name for name in os.listdir(proc) if name.isdigit()]
    except OSError:
        return False
    return any(read_text(os.path.join(proc, pid, "comm")) == "fbcp" for pid in pids)


def pick_framebuffer(boards: list, kind: str, fbcp: bool):
    """The framebuffer number to draw on, or None.

    With fbcp we draw on HDMI. fbcp would paint over anything else.
    """
    hdmi = [number for number, name in boards if is_hdmi(name)]
    panels = [number for number, name in boards if name and not is_hdmi(name)]
    if kind == "hdmi" or (fbcp and hdmi):
        return (hdmi or panels or [None])[0]
    return (panels or [None])[0]


# ====================================================================
# Drawing
# ====================================================================

def parse_color(text, default: tuple) -> tuple:
    """"#f5b301" -> (245, 179, 1)."""
    try:
        if len(text) == 7 and text[0] == "#":
            return tuple(bytes.fromhex(text[1:]))
    except (TypeError, ValueError):
        pass
    return default


class Canvas:
    """A picture in memory. Each row is a bytearray in the screen's own pixel format."""

    def __init__(self, width: int, height: int, bits: int) -> None:
        self.width = width
        self.height = height
        self.bits = bits
        self.size = bits // 8       # bytes for one pixel
        self.rows = [bytearray(width * self.size) for _ in range(height)]

    def pixel(self, color: tuple) -> bytes:
        red, green, blue = color
        if self.bits == 16:         # 5 bits red, 6 bits green, 5 bits blue
            return struct.pack("<H", (red >> 3) << 11 | (green >> 2) << 5 | blue >> 3)
        return bytes((blue, green, red, 255))[:self.size]

    def box(self, x: int, y: int, width: int, height: int, color: tuple) -> None:
        left, right = max(0, x), min(self.width, x + width)
        if left >= right:
            return
        line = self.pixel(color) * (right - left)
        for row in range(max(0, y), min(self.height, y + height)):
            self.rows[row][left * self.size:right * self.size] = line

    def text(self, x: int, y: int, text: str, scale: int, color: tuple) -> None:
        for letter in text:
            code = ord(letter) if " " <= letter <= "~" else ord("?")
            start = (code - 32) * 5
            for column, dots in enumerate(FONT[start:start + 5]):
                for row in range(LETTER_H):
                    if dots >> row & 1:
                        self.box(x + column * scale, y + row * scale, scale, scale, color)
            x += LETTER_W * scale


def text_width(text: str, scale: int) -> int:
    return max(0, len(text) * LETTER_W - 1) * scale


def fit(text: str, width: int, height: int) -> int:
    """The biggest letter size that fits in this space (at least 1)."""
    return max(1, min(width // max(1, len(text) * LETTER_W - 1), height // LETTER_H))


# ====================================================================
# What to show
# ====================================================================

def read_status(path: str, now: float):
    """The miner's numbers, or None when the miner is not running."""
    try:
        data = json.loads(read_text(path))
        fresh = abs(now - float(data["time"])) <= STALE_SECONDS
    except (ValueError, KeyError, TypeError):
        return None
    return data if fresh else None


def number(status, name: str) -> float:
    value = (status or {}).get(name)
    return value if isinstance(value, (int, float)) else 0


def problem(status, joined: bool, addresses: list, server: str, found: bool):
    """What is wrong and what to do about it, as a list of lines. None = all is well.

    The most basic problem comes first: no address, then no rig, then no server.
    """
    if not addresses:
        return ["NO NETWORK", "Plug in the network cable.", "No IP address yet."]
    if not joined:
        answer = "answers" if found else "does not answer"
        lines = ["NOT SET UP YET", "Run a join line on this Pi."]
        return lines + ([f"Server {server} {answer}."] if server else [])
    if status is None:
        return ["MINER STOPPED", "On this Pi, run:", "sudo systemctl restart classcoin-miner"]
    if "offline" not in (status.get("paused") or []):
        return None
    server = str(status.get("server") or server)
    name = server.rpartition(":")[0] or server
    link = status.get("link")
    if link == "no_name":
        return ["SERVER NOT FOUND", f"No address for {name}.", "Check the name and the DNS server."]
    if link == "no_answer":
        return ["NO ANSWER", f"from {server}", "Is it on? Trying again."]
    if link == "refused":
        return ["RIG KEY REFUSED", f"by {name}.", "Run a new join line on this Pi."]
    return ["CONNECTING", f"to {server}"]


def state_text(status: dict, skin: dict) -> tuple:
    """(words, is it good?) for a miner that is talking to its server."""
    reasons = status.get("paused") or []
    if "hot" in reasons:
        return "TOO HOT, RESTING", False
    if "server" in reasons:
        return "PAUSED", False
    return str(skin["producing"]).upper(), True


def speed_text(status) -> str:
    khs = number(status, "khs")
    if khs >= 10_000:
        return f"{khs / 1000:.1f} MH/s"
    return f"{khs:.0f} kH/s"


def ip_addresses() -> list:
    """Like ["172.16.11.111"]: every network card that has an address."""
    found = []
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        for _index, name in socket.if_nameindex():
            if name == "lo":
                continue
            try:   # 0x8915 asks Linux for the address of one network card
                answer = fcntl.ioctl(sock.fileno(), 0x8915, struct.pack("256s", name.encode()[:15]))
            except OSError:
                continue
            found.append(socket.inet_ntoa(answer[20:24]))
    return found


def fetch_skin(pool: str, skin: dict) -> tuple:
    """(name, words and colors of the server, did it answer?). Keeps the old ones if not."""
    host = pool.rpartition(":")[0]
    try:
        with urllib.request.urlopen(f"http://{host}:8080/api/skin", timeout=3) as answer:
            data = json.loads(answer.read(MAX_FILE_BYTES))
        return {name: str(data.get(name, skin[name]))[:40] for name in skin}, True
    except (OSError, ValueError, AttributeError):
        return skin, False


def draw_trouble(canvas: Canvas, lines: list, pad: int, top: int, accent: tuple) -> None:
    """A big title, and what to do about it. Red only when something is wrong."""
    inside, height = canvas.width - 2 * pad, canvas.height
    size = fit(lines[0], inside, height * 18 // 100)
    y = top + height * 12 // 100
    canvas.text(pad, y, lines[0], size, accent if lines[0] in WAITING else BAD)
    y += height * 25 // 100
    longest = max([len(line) for line in lines[1:]] + [24])
    size = fit("x" * longest, inside, height * 8 // 100)
    for line in lines[1:]:
        canvas.text(pad, y, line, size, TEXT)
        y += height * 13 // 100


def draw_mining(canvas: Canvas, status: dict, skin: dict, speeds: list, party: bool,
                pad: int) -> None:
    """Speed, bars, three boxes and the flag holders."""
    width, height = canvas.width, canvas.height
    inside = width - 2 * pad
    accent = parse_color(skin["accent"], (245, 179, 1))
    accent_text = parse_color(skin["accent_text"], (0, 0, 0))
    panel = parse_color(skin["panel"], (26, 33, 41))
    # What it is doing, and how fast.
    words, good = state_text(status, skin)
    size = fit(words, inside, height * 8 // 100)
    canvas.text(pad, height * 17 // 100, words, size, accent if good else BAD)
    if party:
        canvas.box(pad, height * 27 // 100, inside, height * 28 // 100, accent)
        size = fit("BLOCK FOUND!", inside - 2 * pad, height * 20 // 100)
        left = (width - text_width("BLOCK FOUND!", size)) // 2
        canvas.text(left, height * 41 // 100 - LETTER_H * size // 2 + size // 2,
                    "BLOCK FOUND!", size, accent_text)
    else:
        speed = speed_text(status)
        size = fit("00000 kH/s", inside, height * 18 // 100)
        canvas.text(pad, height * 27 // 100, speed, size, TEXT)
        draw_bars(canvas, pad, height * 46 // 100, inside, height * 9 // 100, speeds, accent, panel)

    # Three boxes.
    temp = status.get("temp_c")
    boxes = [("BLOCKS", f"{number(status, 'blocks'):.0f}"),
             ("SHARES", f"{number(status, 'shares_ok'):.0f}"),
             ("TEMP", f"{temp:.0f} C" if isinstance(temp, (int, float)) else "-")]
    box_width = (inside - 2 * pad) // 3
    box_top, box_height = height * 58 // 100, height * 17 // 100
    for index, (label, value) in enumerate(boxes):
        left = pad + index * (box_width + pad)
        canvas.box(left, box_top, box_width, box_height, panel)
        small = fit("SHARES", box_width - 2 * pad, height * 5 // 100)
        big = fit(value.rjust(5), box_width - 2 * pad, height * 9 // 100)
        canvas.text(left + pad, box_top + box_height // 12, label, small, DIM)
        canvas.text(left + pad, box_top + box_height * 45 // 100, value, big, TEXT)

    # Who holds the rig.
    names = [str(name) for name in status.get("flags") or []]
    line = f"{str(skin['flags']).capitalize()}: {', '.join(names) or 'none'}"
    size = fit("x" * 26, inside, height * 6 // 100)
    room = (inside // size + 1) // LETTER_W
    if len(line) > room:
        line = line[:max(0, room - 2)] + ".."
    canvas.text(pad, height * 78 // 100, line, size, TEXT if names else DIM)


def draw(canvas: Canvas, status, skin: dict, addresses: list, speeds: list,
         party: bool, hostname: str, trouble=None) -> None:
    """The whole picture. Sizes come from the screen, so any screen works.

    trouble is a list of lines from problem(). They take the place of the numbers.
    """
    width, height = canvas.width, canvas.height
    accent = parse_color(skin["accent"], (245, 179, 1))
    accent_text = parse_color(skin["accent_text"], (0, 0, 0))
    panel = parse_color(skin["panel"], (26, 33, 41))
    background = parse_color(skin["background"], (15, 20, 25))
    pad = max(4, width // 40)
    inside = width - 2 * pad
    canvas.box(0, 0, width, height, background)

    # Top bar: rig name on the left, resource on the right.
    bar = height * 14 // 100
    rig = str((status or {}).get("rig") or hostname)
    resource = str(skin["resource"])
    canvas.box(0, 0, width, bar, accent)
    size = fit(rig + "  " + resource, inside, bar * 7 // 10)
    top = (bar - LETTER_H * size) // 2 + size // 2
    canvas.text(pad, top, rig, size, accent_text)
    canvas.text(width - pad - text_width(resource, size), top, resource, size, accent_text)

    if trouble:
        draw_trouble(canvas, trouble, pad, bar, accent)
    else:
        draw_mining(canvas, status or {}, skin, speeds, party, pad)

    # Bottom bar: how to reach this Pi.
    foot = height * 86 // 100
    canvas.box(0, foot, width, height - foot, panel)
    address = "IP " + "  ".join(addresses[:2]) if addresses else "NO NETWORK"
    size = fit(address, inside, (height - foot) * 7 // 10)
    canvas.text(pad, foot + (height - foot - LETTER_H * size) // 2 + size // 2, address, size,
                accent if addresses else BAD)


def draw_bars(canvas: Canvas, x: int, y: int, width: int, height: int, speeds: list,
              color: tuple, empty: tuple) -> None:
    """One bar for each speed we saw. The newest is on the right."""
    step = max(2, width // HISTORY)
    count = min(HISTORY, width // step)
    shown = ([0] * count + speeds)[-count:]
    top = max(max(shown), 1)
    x += width - count * step      # the newest bar touches the right side
    for index, speed in enumerate(shown):
        tall = max(1, int(height * speed / top))
        canvas.box(x + index * step, y + height - tall, step - 1, tall, color if speed else empty)


# ====================================================================
# The screen itself
# ====================================================================

class Screen:
    def __init__(self, index: int, folder: str = GRAPHICS_DIR, device: str = "") -> None:
        base = os.path.join(folder, f"fb{index}")
        width, height = read_text(os.path.join(base, "virtual_size")).split(",")
        self.bits = int(read_text(os.path.join(base, "bits_per_pixel")))
        if self.bits not in (16, 24, 32):
            raise ValueError(f"fb{index} has {self.bits} bits per pixel. We know 16, 24 and 32.")
        self.width, self.height = int(width), int(height)
        stride = read_text(os.path.join(base, "stride"))
        self.stride = int(stride) if stride.isdigit() else self.width * self.bits // 8
        self.fd = os.open(device or f"/dev/fb{index}", os.O_WRONLY)
        self.shown = [b""] * self.height

    def show(self, canvas: Canvas) -> None:
        """Send only the rows that changed. The small screens are slow."""
        for y, row in enumerate(canvas.rows):
            if row != self.shown[y]:
                os.pwrite(self.fd, row, y * self.stride)
                self.shown[y] = bytes(row)


def text_console(on: bool) -> None:
    """Turn the login text and blinking cursor on tty1 off or on (we own tty1 as a service)."""
    kdsetmode, kd_text, kd_graphics = 0x4B3A, 0, 1
    try:
        fcntl.ioctl(0, kdsetmode, kd_text if on else kd_graphics)
    except OSError:
        pass    # not a console: fine when testing


def run(screen: Screen, pool: str, status_file: str) -> None:
    skin = dict(SKIN)
    hostname = socket.gethostname()
    speeds = []
    blocks, party_until, last_time = None, 0.0, None
    skin_at, found = 0.0, False
    while True:
        now = time.monotonic()
        addresses = ip_addresses()
        joined = os.path.exists(MINER_SERVICE)
        if pool and addresses and now >= skin_at:
            skin, found = fetch_skin(pool, skin)
            skin_at = time.monotonic() + (SKIN_SECONDS if found and joined else RETRY_SECONDS)
        status = read_status(status_file, time.time())
        if status is not None and status["time"] != last_time:
            last_time = status["time"]
            speeds = (speeds + [number(status, "khs")])[-HISTORY:]
            if blocks is not None and number(status, "blocks") > blocks:
                party_until = now + BLOCK_PARTY_SECONDS
            blocks = number(status, "blocks")
        canvas = Canvas(screen.width, screen.height, screen.bits)
        trouble = problem(status, joined, addresses,
                          pool.rpartition(":")[0], found)
        draw(canvas, status, skin, addresses, speeds, now < party_until, hostname, trouble)
        screen.show(canvas)
        time.sleep(REDRAW_SECONDS)


def wait_for_screen(kind: str) -> Screen:
    """At boot the screen's driver may be a few seconds late."""
    while True:
        index = pick_framebuffer(framebuffers(), kind, fbcp_running())
        if index is not None:
            print(f"Using /dev/fb{index}.", flush=True)
            return Screen(index)
        print("No screen yet. Looking again in 5 seconds.", flush=True)
        time.sleep(5)


def on_sigterm(signum, frame) -> None:
    raise SystemExit(0)


def main() -> int:
    parser = argparse.ArgumentParser(description="ClassCoin miner status screen")
    parser.add_argument("--find", action="store_true",
                        help="print the kind of screen (panel or hdmi) and stop")
    parser.add_argument("--kind", choices=("panel", "hdmi"), default="panel")
    parser.add_argument("--pool", default="", help="SERVER:3333, for the name and colors")
    parser.add_argument("--status-file", default=STATUS_FILE)
    args = parser.parse_args()
    if args.find:
        kind = find_kind(framebuffers(), lcd_show_marker())
        print(kind)
        return 0 if kind else 1
    signal.signal(signal.SIGTERM, on_sigterm)
    screen = wait_for_screen(args.kind)
    text_console(on=False)
    try:
        run(screen, args.pool, args.status_file)
    finally:
        text_console(on=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
