"""Full screen presenting, as Acrobat's full screen mode does it.

Ctrl+L (or View > Present full screen) shows one page at a time on black,
filling the screen; the keys, clicks and wheel turn pages; Esc leaves and puts
the window back as it was. What Windows says about the window - its size
against the monitor, whether it has a caption, whether it is maximised - is
read from Windows itself rather than taken from the code that asked for it.

No screenshots: nothing here needs pixels, so nothing here takes any.
"""
import ctypes
import io
import os
import sys
import threading
import time
from ctypes import wintypes

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))

import sandbox  # noqa: E402

import pymupdf as fitz  # noqa: E402
import webview  # noqa: E402

from backend import titlebar  # noqa: E402
from backend.api import Api  # noqa: E402

UI = os.path.join(ROOT, "ui", "index.html")
DECK = os.path.join(sandbox.DIR, "deck.pdf")
fails = []

user32 = ctypes.windll.user32
GWL_STYLE = -16
WS_CAPTION = 0x00C00000


def check(label, got, want):
    ok = want(got) if callable(want) else got == want
    if not ok:
        fails.append((label, got))
    print("  %s %-56s %r" % ("ok  " if ok else "BUG ", label, got), flush=True)


def build():
    doc = fitz.open()
    for n in range(4):
        # The third page is landscape: a deck mixes them, and each page is
        # fitted to the screen on its own.
        size = (792, 612) if n == 2 else (612, 792)
        page = doc.new_page(width=size[0], height=size[1])
        page.insert_text(fitz.Point(60, 120), "SLIDE %d" % (n + 1), fontsize=40)
    # A link from the first page to the last, which a presenter can click.
    doc[0].insert_link({"kind": fitz.LINK_GOTO, "from": fitz.Rect(60, 300, 300, 360),
                        "page": 3, "to": fitz.Point(0, 0)})
    doc.save(DECK)
    doc.close()


build()


class MONITORINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT),
                ("rcWork", wintypes.RECT), ("dwFlags", wintypes.DWORD)]


def hwnd():
    found = titlebar._our_windows()
    return found[0] if found else None


def window_rect(h):
    box = wintypes.RECT()
    user32.GetWindowRect(wintypes.HWND(h), ctypes.byref(box))
    return (box.left, box.top, box.right, box.bottom)


def monitor_rect(h):
    monitor = user32.MonitorFromWindow(wintypes.HWND(h), 2)   # nearest
    info = MONITORINFO()
    info.cbSize = ctypes.sizeof(MONITORINFO)
    user32.GetMonitorInfoW(monitor, ctypes.byref(info))
    r = info.rcMonitor
    return (r.left, r.top, r.right, r.bottom)


def has_caption(h):
    return bool(user32.GetWindowLongW(wintypes.HWND(h), GWL_STYLE) & WS_CAPTION)


def drive(window):
    threading.Thread(target=lambda: (time.sleep(200), print("WATCHDOG", flush=True),
                                     os._exit(2)), daemon=True).start()
    js = window.evaluate_js
    for _ in range(80):
        if js("!!(window.pywebview && window.pywebview.api) && typeof S !== 'undefined'"):
            break
        time.sleep(0.25)
    time.sleep(1.0)

    def key(name, **mods):
        flags = ", ".join("%s: true" % m for m in mods)
        js("document.dispatchEvent(new KeyboardEvent('keydown', {key: %r, bubbles: true%s}))"
           % (name, (", " + flags) if flags else ""))

    def wait(expr, want, seconds=8.0):
        deadline = time.time() + seconds
        got = js(expr)
        while got != want and time.time() < deadline:
            time.sleep(0.15)
            got = js(expr)
        return got

    print("== nothing open ==")
    key("l", ctrlKey=True)
    time.sleep(0.8)
    check("Ctrl+L with no document does nothing", js("PRESENT.on"), False)

    js("window.openOnStart(%r)" % DECK.replace("\\", "/"))
    wait("!!(S.info && S.info.page_count)", True)
    js("gotoPage(1)")
    time.sleep(1.0)
    h = hwnd()
    before = window_rect(h)
    check("the window starts with its caption", has_caption(h), True)

    print("")
    print("== Ctrl+L presents, from the page in front ==")
    key("l", ctrlKey=True)
    check("presenting", wait("PRESENT.on", True), True)
    check("it starts on the page that was in front", wait("PRESENT.shown", 1), 1)
    check("the presentation covers the window",
          js("!document.getElementById('present').hidden"), True)
    time.sleep(0.6)
    check("the window fills the monitor", window_rect(h), monitor_rect(h))
    check("and has no caption", has_caption(h), False)
    check("the page fills the screen one way or the other",
          js("""(function () {
                const i = document.getElementById('present-img');
                const w = i.getBoundingClientRect();
                return Math.abs(w.width - innerWidth) <= 1 || Math.abs(w.height - innerHeight) <= 1;
              })()"""), True)
    check("without spilling over either edge",
          js("""(function () {
                const w = document.getElementById('present-img').getBoundingClientRect();
                return w.width <= innerWidth + 0.5 && w.height <= innerHeight + 0.5;
              })()"""), True)
    check("drawn at the screen's own resolution, not stretched",
          js("""(function () {
                const i = document.getElementById('present-img');
                return i.naturalWidth >= Math.floor(i.getBoundingClientRect().width
                                                    * (devicePixelRatio || 1)) - 2;
              })()"""), True)
    check("it says how to leave", js("document.getElementById('present-hint').textContent"),
          lambda t: "Esc" in (t or ""))

    print("")
    print("== the keys turn pages, and nothing else hears them ==")
    key("ArrowRight")
    check("Right goes on", wait("PRESENT.shown", 2), 2)
    check("a landscape page is fitted on its own",
          js("""(function () {
                const w = document.getElementById('present-img').getBoundingClientRect();
                return w.width > w.height;
              })()"""), True)
    key(" ")
    check("Space goes on", wait("PRESENT.shown", 3), 3)
    key("ArrowRight")
    time.sleep(0.6)
    check("past the last page it stays put", js("PRESENT.shown"), 3)
    check("and says so", js("document.getElementById('present-hint').textContent"),
          lambda t: "Last page" in (t or ""))
    key("ArrowLeft")
    check("Left goes back", wait("PRESENT.shown", 2), 2)
    key("Home")
    check("Home goes to the first page", wait("PRESENT.shown", 0), 0)
    key("End")
    check("End goes to the last", wait("PRESENT.shown", 3), 3)
    key("2")
    key("Enter")
    check("typing 2 then Enter goes to page 2", wait("PRESENT.shown", 1), 1)
    check("the viewer underneath never moved", js("S.page"), 1)
    key("z", ctrlKey=True)
    key("Delete")
    check("editing keys are ignored while presenting", js("PRESENT.on"), True)

    print("")
    print("== the mouse ==")
    js("document.getElementById('present').click()")
    check("a click goes on", wait("PRESENT.shown", 2), 2)
    js("document.getElementById('present').dispatchEvent("
       "new MouseEvent('contextmenu', {bubbles: true, cancelable: true}))")
    check("a right-click goes back", wait("PRESENT.shown", 1), 1)
    js("document.getElementById('present').dispatchEvent("
       "new WheelEvent('wheel', {deltaY: 120, bubbles: true, cancelable: true}))")
    check("the wheel goes on", wait("PRESENT.shown", 2), 2)
    key("Home")
    wait("PRESENT.shown", 0)
    time.sleep(0.8)
    check("the page's link is there to click",
          js("document.querySelectorAll('#present-links a').length"), 1)
    js("document.querySelector('#present-links a').click()")
    check("clicking a link goes where it points", wait("PRESENT.shown", 3), 3)

    print("")
    print("== Esc leaves, and the window is as it was ==")
    key("Escape")
    check("no longer presenting", wait("PRESENT.on", False), False)
    check("the presentation is gone",
          wait("document.getElementById('present').hidden", True), True)
    time.sleep(1.0)
    check("the caption is back", has_caption(h), True)
    check("the window is its old size and place", window_rect(h), before)
    check("the viewer is on the page the presentation ended on", wait("S.page", 3), 3)
    check("and draws it", wait("document.getElementById('pagenum').value", "4"), "4")

    print("")
    print("== a maximised window comes back maximised ==")
    window.maximize()
    time.sleep(1.5)
    check("maximised to begin with", bool(user32.IsZoomed(wintypes.HWND(h))), True)
    js("document.querySelector('.menu li[data-act=\"present\"]').click()")
    check("the View menu presents too", wait("PRESENT.on", True), True)
    wait("PRESENT.shown", 3)
    time.sleep(0.5)
    check("full screen from maximised fills the monitor", window_rect(h), monitor_rect(h))
    key("l", ctrlKey=True)
    check("Ctrl+L leaves as well", wait("PRESENT.on", False), False)
    time.sleep(1.5)
    check("maximised again", bool(user32.IsZoomed(wintypes.HWND(h))), True)
    check("with its caption", has_caption(h), True)

    print("")
    print("== the button ==")
    js("document.getElementById('presentbtn').click()")
    check("the button by the zoom presents", wait("PRESENT.on", True), True)
    key("Escape")
    check("and Esc leaves", wait("PRESENT.on", False), False)
    time.sleep(1.0)

    window.destroy()


api = Api()
w = webview.create_window("Platen PDF", url=UI, js_api=api, width=1100, height=800)
api.attach_window(w)
titlebar.attach(w)
webview.start(drive, w)

print("")
print("RESULT:", "PASS" if not fails else "FAIL")
for item in fails:
    print("  -", item)
sys.exit(1 if fails else 0)
