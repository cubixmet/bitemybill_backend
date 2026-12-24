#!/usr/bin/env python3
"""BiteMyBills print helper.

Run it on one computer in the shop. It fetches prints from your restaurant's server and sends them
to thermal printers on the network, or installed on this computer by USB or Bluetooth. Phones,
tablets and iPads can then print too, without any driver.

You need Python 3.9 or newer, and Chrome, Edge or Chromium. Nothing else has to be installed.

First time:   python3 bitemybill_print.py --server https://your-server/api/v1 --key YOUR-KEY
After that:   python3 bitemybill_print.py

Text is drawn as a picture, so Malayalam, Hindi and the ₹ sign come out right on every printer.
"""

import argparse
import base64
import ipaddress
import json
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

HOME = Path.home() / ".bitemybill-print"
CONFIG = HOME / "config.json"
DOTS = {"58": 384, "80": 576}
LOOK_EVERY = 2  # seconds between checks for a new print
HELLO_EVERY = 20

BROWSERS = [
    "google-chrome",
    "google-chrome-stable",
    "chromium",
    "chromium-browser",
    "microsoft-edge",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
]

# Draws the rows on a canvas and leaves the dots, one bit each, in the page as text.
PAGE = r"""<!doctype html><meta charset="utf-8"><body><pre id="out"></pre><script>
const DATA = __DATA__;
const W = DATA.width, BASE = W < 500 ? 23 : 25, GAP = 10;
const FONT = '"Noto Sans","Noto Sans Malayalam","Noto Sans Devanagari","Nirmala UI","Malayalam Sangam MN",system-ui,Arial,sans-serif';
const canvas = document.createElement("canvas");
let ctx = canvas.getContext("2d");
const split = (t) => window.Intl && Intl.Segmenter ? [...new Intl.Segmenter().segment(t)].map((s) => s.segment) : [...t];
const font = (size, bold) => `${bold ? 700 : 500} ${Math.round(BASE * size)}px ${FONT}`;
const wide = (t) => ctx.measureText(t).width;

function wrap(text, max) {
  const lines = [];
  for (const part of String(text).split("\n")) {
    const indent = part.match(/^ */)[0];
    let line = indent;
    for (const word of part.trim().split(/ +/)) {
      const longer = line.trim() ? line + " " + word : line + word;
      if (wide(longer) <= max) { line = longer; continue; }
      if (line.trim()) { lines.push(line); line = indent; }
      for (const letter of split(word)) {
        if (wide(line + letter) > max && line.trim()) { lines.push(line); line = indent; }
        line += letter;
      }
    }
    lines.push(line);
  }
  return lines;
}

function layout(draw) {
  let y = 4;
  const put = (text, x, width, align, top) => {
    if (!draw) return;
    ctx.textAlign = align;
    ctx.fillText(text, align === "center" ? x + width / 2 : align === "right" ? x + width : x, top);
  };
  const block = (text, x, width, align, height) => {
    const lines = wrap(text, width);
    lines.forEach((line, i) => put(line, x, width, align, y + i * height));
    return lines.length * height;
  };
  for (const row of DATA.rows) {
    const size = row.size || 1, height = Math.round(BASE * size * 1.35);
    ctx.font = font(size, row.bold);
    if (row.t === "image") {
      // Never larger than it is, and never wider than the paper.
      const scale = Math.min(1, W / row.width), w = Math.round(row.width * scale), h = Math.round(row.height * scale);
      if (draw) picture(row.src, Math.round((W - w) / 2), y, w, h);
      y += h + 8;
    } else if (row.t === "rule") {
      if (draw) for (let x = 0; x < W; x += 10) ctx.fillRect(x, y + 8, 6, 2);
      y += 18;
    } else if (row.t === "gap") {
      y += height;
    } else if (row.t === "text") {
      y += block(row.text, 0, W, row.align, height);
    } else if (row.t === "pair") {
      const right = row.right ? Math.min(wide(row.right), W * 0.6) : 0;
      const a = block(row.left, 0, W - right - (right ? GAP : 0), "left", height);
      const b = right ? block(row.right, W - right - 1, right + 1, "right", height) : 0;
      y += Math.max(a, b);
    } else if (row.t === "item" && W < 500) {
      // Narrow paper: the name on a line of its own.
      if (row.bold) { put(row.name, 0, W, "left", y); put(row.amount, 0, W, "right", y); y += height; continue; }
      y += block(row.name, 0, W, "left", height);
      put(`   ${row.qty} × ${row.rate}`, 0, W, "left", y);
      put(row.amount, 0, W, "right", y);
      y += height;
    } else if (row.t === "item") {
      const qty = 84, rate = 104, amount = 118, name = W - qty - rate - amount;
      const used = block(row.name, 0, name - 6, "left", height);
      put(row.qty, name, qty - 6, "right", y);
      put(row.rate, name + qty, rate - 6, "right", y);
      put(row.amount, name + qty + rate, amount, "right", y);
      y += used;
    }
  }
  return y + 4;
}

// A thermal printer has no grey. Spreading the error keeps photos and shaded logos readable.
function picture(src, x, y, w, h) {
  ctx.drawImage(pictures[src], x, y, w, h);
  const area = ctx.getImageData(x, y, w, h), d = area.data, grey = new Float32Array(w * h);
  for (let i = 0; i < grey.length; i++) grey[i] = d[i * 4];
  for (let i = 0; i < grey.length; i++) {
    const black = grey[i] < 128, off = grey[i] - (black ? 0 : 255), col = i % w;
    d[i * 4] = d[i * 4 + 1] = d[i * 4 + 2] = black ? 0 : 255;
    if (col + 1 < w) grey[i + 1] += (off * 7) / 16;
    if (col) grey[i + w - 1] += (off * 3) / 16;
    grey[i + w] += (off * 5) / 16;
    if (col + 1 < w) grey[i + w + 1] += off / 16;
  }
  ctx.putImageData(area, x, y);
}

const pictures = {};
for (const row of DATA.rows) {
  if (row.t !== "image") continue;
  pictures[row.src] = document.body.appendChild(new Image());
  pictures[row.src].src = row.src;
}

// Pictures in the page are ready by now.
window.addEventListener("load", () => {
const H = layout(false);
canvas.width = W; canvas.height = H;
ctx = canvas.getContext("2d", { willReadFrequently: true });
ctx.fillStyle = "#fff"; ctx.fillRect(0, 0, W, H);
ctx.fillStyle = "#000"; ctx.textBaseline = "top";
layout(true);
const px = ctx.getImageData(0, 0, W, H).data, dots = new Uint8Array((W / 8) * H);
for (let i = 0; i < W * H; i++) if (px[i * 4] < 150) dots[i >> 3] |= 128 >> (i & 7);
let text = "";
for (let i = 0; i < dots.length; i += 4096) text += String.fromCharCode(...dots.subarray(i, i + 4096));
document.getElementById("out").textContent = "DOTS:" + H + ":" + btoa(text) + ":END";
});
</script>"""


class PrintProblem(Exception):
    """Something the person in the shop can act on."""


def say(message):
    print(f"{time.strftime('%H:%M:%S')}  {message}", flush=True)


# ---- drawing ----


def find_browser():
    for name in BROWSERS:
        found = shutil.which(name) or (name if os.path.isfile(name) else None)
        if found:
            return found
    return None


def draw(rows, paper, browser):
    """Rows of text to (dots, height), one bit for each dot."""
    width = DOTS[paper]
    data = json.dumps({"width": width, "rows": rows}).replace("<", "\\u003c")
    # A profile of its own, kept between prints: starting with a new one takes seconds.
    profile = HOME / "browser"
    profile.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="bitemybill-") as folder:
        page = Path(folder) / "print.html"
        page.write_text(PAGE.replace("__DATA__", data), encoding="utf-8")
        command = [
            browser,
            "--headless=new",
            "--disable-gpu",
            "--disable-extensions",
            "--no-first-run",
            # Nothing that looks at the internet or the password store: it only draws a page from this disk.
            "--disable-background-networking",
            "--disable-component-update",
            "--disable-sync",
            "--use-mock-keychain",
            "--password-store=basic",
            f"--user-data-dir={profile}",
            "--dump-dom",
            page.as_uri(),
        ]
        try:
            result = subprocess.run(command, capture_output=True, timeout=40, stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            raise PrintProblem("The browser on the shop computer did not answer") from None
    found = re.search(rb"DOTS:(\d+):([A-Za-z0-9+/=]+):END", result.stdout)
    if not found:
        raise PrintProblem("The browser on the shop computer could not draw the print")
    return base64.b64decode(found[2]), int(found[1])


def as_commands(dots, height, paper, cut):
    """Dots to the ESC/POS commands that almost every thermal printer understands."""
    across = DOTS[paper] // 8
    out = bytearray(b"\x1b\x40")  # start clean
    for top in range(0, height, 128):
        rows = min(128, height - top)
        out += b"\x1d\x76\x30\x00" + across.to_bytes(2, "little") + rows.to_bytes(2, "little")
        out += dots[top * across : (top + rows) * across]
    out += b"\x1b\x64\x04"  # move the paper past the cutter
    if cut:
        out += b"\x1d\x56\x42\x00"
    return bytes(out)


# ---- printers ----


def _ask(connection, question):
    """One status byte, or None from the many printers that do not answer."""
    try:
        connection.sendall(b"\x10\x04" + bytes([question]))
        connection.settimeout(1)
        return (connection.recv(1) or [None])[0]
    except socket.timeout:
        return None
    finally:
        connection.settimeout(20)


def send_network(host, port, data):
    try:
        with socket.create_connection((host, port), timeout=6) as connection:
            paper = _ask(connection, 4)
            if paper is not None and paper & 0x60:
                raise PrintProblem("The printer is out of paper")
            if paper is not None:
                state = _ask(connection, 1)
                if state is not None and state & 0x08:
                    raise PrintProblem("The printer is off line. Check its cover and its error light")
            connection.sendall(data)
            connection.shutdown(socket.SHUT_WR)
            connection.settimeout(3)
            try:
                while connection.recv(64):
                    pass
            except socket.timeout:
                pass
    except PrintProblem:
        raise
    except OSError as exc:
        raise PrintProblem(f"No connection to the printer at {host}:{port} ({exc.strerror or exc})") from exc


def send_queue(queue, data):
    if os.name == "nt":
        return _send_windows(queue, data)
    result = subprocess.run(["lp", "-d", queue, "-o", "raw"], input=data, capture_output=True, timeout=30)
    if result.returncode:
        raise PrintProblem(result.stderr.decode(errors="replace").strip()[:200] or f"{queue} refused the print")


def _send_windows(queue, data):
    import ctypes
    from ctypes import wintypes

    class DocInfo(ctypes.Structure):
        _fields_ = [("name", wintypes.LPWSTR), ("output", wintypes.LPWSTR), ("kind", wintypes.LPWSTR)]

    spool = ctypes.WinDLL("winspool.drv", use_last_error=True)
    spool.OpenPrinterW.argtypes = [wintypes.LPWSTR, ctypes.POINTER(wintypes.HANDLE), ctypes.c_void_p]
    spool.StartDocPrinterW.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(DocInfo)]
    spool.WritePrinter.argtypes = [wintypes.HANDLE, ctypes.c_char_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    for name in ("StartPagePrinter", "EndPagePrinter", "EndDocPrinter", "ClosePrinter"):
        getattr(spool, name).argtypes = [wintypes.HANDLE]
    handle, written = wintypes.HANDLE(), wintypes.DWORD()
    if not spool.OpenPrinterW(queue, ctypes.byref(handle), None):
        raise PrintProblem(f"{queue} is not installed on this computer")
    try:
        info = DocInfo("BiteMyBills", None, "RAW")
        if not spool.StartDocPrinterW(handle, 1, ctypes.byref(info)):
            raise PrintProblem(f"{queue} did not accept the print")
        spool.StartPagePrinter(handle)
        done = spool.WritePrinter(handle, data, len(data), ctypes.byref(written))
        spool.EndPagePrinter(handle)
        spool.EndDocPrinter(handle)
        if not done or written.value != len(data):
            raise PrintProblem(f"{queue} stopped in the middle of the print")
    finally:
        spool.ClosePrinter(handle)


def installed_printers():
    if os.name == "nt":
        command = ["powershell", "-NoProfile", "-Command", "Get-Printer | Select-Object -ExpandProperty Name"]
    else:
        command = ["lpstat", "-e"]
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=20, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return []
    return [line.strip() for line in result.stdout.splitlines() if line.strip()][:50]


# ---- the server ----


class Server:
    def __init__(self, address, key):
        self.address, self.key = address.rstrip("/"), key

    def post(self, path, body=None):
        request = urllib.request.Request(
            f"{self.address}/printing/helper/{path}",
            data=json.dumps(body or {}).encode(),
            headers={"Content-Type": "application/json", "X-Print-Key": self.key, "User-Agent": "print-helper"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=20) as reply:
            return json.load(reply)

    def tell(self, job, ok, error=""):
        """Keep trying: if the server does not hear about a print, somebody prints it twice."""
        for wait in (0, 1, 2, 5, 10, 20, 30):
            time.sleep(wait)
            try:
                return self.post(f"jobs/{job['id']}/done/", {"ok": ok, "error": error})
            except urllib.error.HTTPError as exc:
                if exc.code < 500:
                    return None
            except OSError:
                pass
        say(f"Could not report {job['title']} to the server")
        return None


def print_job(job, browser):
    dots, height = draw(job["rows"], job["paper"], browser)
    data = as_commands(dots, height, job["paper"], job["cut"]) * job["copies"]
    if job["connection"] == "network":
        send_network(job["host"], job["port"], data)
    else:
        send_queue(job["queue"], data)


def safe_address(address):
    """The key must not travel over the internet unprotected. Inside the shop, http is fine."""
    parts = urlsplit(address)
    if parts.scheme == "https":
        return True
    if parts.scheme != "http":
        return False
    if parts.hostname == "localhost":
        return True
    try:
        return ipaddress.ip_address(parts.hostname).is_private
    except ValueError:
        return False


def settings(arguments):
    saved = json.loads(CONFIG.read_text()) if CONFIG.exists() else {}
    server, key = arguments.server or saved.get("server"), arguments.key or saved.get("key")
    if not server or not key:
        sys.exit("Open Printers in BiteMyBills, add a shop computer, and use the command shown there.")
    if not safe_address(server):
        sys.exit("The server address must start with https://")
    if arguments.server or arguments.key:
        HOME.mkdir(mode=0o700, exist_ok=True)
        CONFIG.touch(mode=0o600)
        CONFIG.write_text(json.dumps({"server": server, "key": key}))
    return server, key


def main():
    parser = argparse.ArgumentParser(description="Sends BiteMyBills prints to the printers in the shop.")
    parser.add_argument("--server", help="address of your server, ending in /api/v1")
    parser.add_argument("--key", help="the key shown when you added this computer in Printers")
    parser.add_argument("--once", action="store_true", help="print what is waiting, then stop")
    arguments = parser.parse_args()
    server = Server(*settings(arguments))
    browser = find_browser()
    if not browser:
        sys.exit("Install Google Chrome, Microsoft Edge or Chromium first. It draws the text.")

    said_hello, connected = 0.0, None
    while True:
        try:
            if time.monotonic() - said_hello > HELLO_EVERY or connected is None:
                about = {"system": f"{platform.system()} {platform.release()}"[:80], "queues": installed_printers()}
                hello = server.post("hello/", about)
                said_hello = time.monotonic()
                if not connected:
                    say(f"Ready for {hello['restaurant']}. Keep this window open.")
                connected = True
            job = server.post("next/")["job"]
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                sys.exit("This key does not work any more. Add the computer again in Printers.")
            say(f"The server answered {exc.code}. Trying again.")
            time.sleep(10)
            continue
        except (OSError, ValueError):
            if connected is not False:
                say("No connection to the server. Trying again until it is back.")
            connected = False
            time.sleep(5)
            continue
        if job is None:
            if arguments.once:
                return
            time.sleep(LOOK_EVERY)
            continue
        try:
            print_job(job, browser)
        except PrintProblem as exc:
            say(f"{job['title']}: {exc}")
            server.tell(job, False, str(exc))
        except Exception as exc:  # one bad print must not stop the others
            say(f"{job['title']}: {exc!r}")
            server.tell(job, False, "The print helper had a fault. See its window on the shop computer.")
        else:
            say(f"{job['title']} printed")
            server.tell(job, True)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
