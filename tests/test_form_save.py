"""What is typed into a form field is in the file once it is saved.

Reported from use: a W-9 filled in and saved showed none of what had been
typed. Pressing Ctrl+S with the cursor still in a field did nothing at all -
the field kept the key to itself - and because the typing had not been
stored yet, the document did not count as changed, so closing it asked
nothing and the typing was lost.

Every check here reads the saved file back from disk: what the window shows
is not the question.
"""
import io
import os
import shutil
import sys
import threading
import time

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))

import sandbox  # noqa: E402

import pymupdf as fitz  # noqa: E402
import webview  # noqa: E402

from backend import forms  # noqa: E402
from backend.api import Api  # noqa: E402

UI = os.path.join(ROOT, "ui", "index.html")
BLANK = os.path.join(sandbox.DIR, "blank-form.pdf")
fails = []


def check(label, got, want):
    ok = want(got) if callable(want) else got == want
    if not ok:
        fails.append((label, got))
    print("  %s %-58s %r" % ("ok  " if ok else "BUG ", label, got), flush=True)


doc = fitz.open()
doc.new_page(width=612, height=792)
forms.add_field(doc, 0, "text", [72, 100, 400, 122], "business_name")
forms.add_field(doc, 0, "text", [72, 140, 400, 162], "account_numbers")
doc.save(BLANK)
doc.close()


def on_disk(path, name):
    with fitz.open(path) as saved:
        for widget in saved[0].widgets():
            if widget.field_name == name:
                return widget.field_value
    return None


def drive(window):
    threading.Thread(target=lambda: (time.sleep(200), print("WATCHDOG", flush=True),
                                     os._exit(2)), daemon=True).start()
    js = window.evaluate_js
    for _ in range(80):
        if js("!!(window.pywebview && window.pywebview.api) && typeof S !== 'undefined'"):
            break
        time.sleep(0.25)
    js("window.confirm = () => true;")

    def wait(expr, want, seconds=8.0):
        deadline = time.time() + seconds
        got = js(expr)
        while got != want and time.time() < deadline:
            time.sleep(0.2)
            got = js(expr)
        return got

    def start(tag):
        """A fresh copy of the blank form, open with the field tool."""
        path = os.path.join(sandbox.DIR, "form-%s.pdf" % tag)
        shutil.copyfile(BLANK, path)
        js("window.openOnStart(%r)" % path.replace("\\", "/"))
        wait("!!(S.info && S.info.name === %r)" % os.path.basename(path), True)
        js("setTool('field')")
        wait("!!document.getElementById('ff0')", True)
        return path

    def type_on_page(name, text):
        js("""(function () {
                const f = S.fields.find(x => x.name === %r);
                editField(f, hitFor(f.xref));
                document.querySelector('.fieldedit').value = %r;
              })()""" % (name, text))

    def ctrl_s(target):
        js("%s.dispatchEvent(new KeyboardEvent('keydown', "
           "{key: 's', ctrlKey: true, bubbles: true, cancelable: true}))" % target)

    def finish(path):
        js("closeTab(PANES[focusedPane].tab)")
        wait("PANES.reduce((n, p) => n + p.tabs.length, 0) <= 1", True)

    print("== Ctrl+S with the cursor still in the field on the page ==")
    path = start("page")
    type_on_page("business_name", "Galvanize Holdings")
    ctrl_s("document.querySelector('.fieldedit')")
    time.sleep(2.5)
    check("what was typed is in the saved file",
          on_disk(path, "business_name"), "Galvanize Holdings")
    check("and the document is not left marked unsaved",
          js("!!(S.info && S.info.dirty)"), False)
    check("the field box has closed", js("!!document.querySelector('.fieldedit')"), False)
    finish(path)

    print("")
    print("== Ctrl+S with the cursor still in the panel's box ==")
    path = start("panel")
    js("(function () { const i = document.getElementById('ff1');"
       " i.focus(); i.value = 'ACCT-7781'; })()")
    ctrl_s("document.getElementById('ff1')")
    time.sleep(2.5)
    check("what was typed in the panel is in the saved file",
          on_disk(path, "account_numbers"), "ACCT-7781")
    finish(path)

    print("")
    print("== File > Save straight after typing ==")
    path = start("menu")
    type_on_page("business_name", "Typed then saved")
    # What a mouse does: pressing on the menu takes focus from the field,
    # then the click lands on Save.
    js("""(function () {
            document.querySelector('.fieldedit').dispatchEvent(new FocusEvent('blur'));
            document.querySelector('.menu li[data-act="save"]').click();
          })()""")
    time.sleep(2.5)
    check("the saved file has it", on_disk(path, "business_name"), "Typed then saved")
    check("and nothing is left unsaved", js("!!(S.info && S.info.dirty)"), False)
    finish(path)

    print("")
    print("== Enter, then Ctrl+S, as before ==")
    path = start("enter")
    type_on_page("business_name", "Entered first")
    js("document.querySelector('.fieldedit').dispatchEvent("
       "new KeyboardEvent('keydown', {key: 'Enter', bubbles: true}))")
    wait("!!(S.info && S.info.dirty)", True)
    ctrl_s("document")
    time.sleep(2.5)
    check("still saved", on_disk(path, "business_name"), "Entered first")
    finish(path)

    print("")
    print("== Escape still throws the typing away ==")
    path = start("escape")
    type_on_page("business_name", "Never meant")
    js("document.querySelector('.fieldedit').dispatchEvent("
       "new KeyboardEvent('keydown', {key: 'Escape', bubbles: true}))")
    time.sleep(0.5)
    ctrl_s("document")
    time.sleep(2.0)
    check("nothing was written", on_disk(path, "business_name"), lambda v: not v)
    finish(path)

    # Let the last calls answer before the window goes, or pywebview reports
    # a reply to a window that no longer exists.
    time.sleep(1.5)
    window.destroy()


api = Api()
w = webview.create_window("Platen PDF", url=UI, js_api=api, width=1200, height=900)
api.attach_window(w)
webview.start(drive, w)

print("")
print("RESULT:", "PASS" if not fails else "FAIL")
for item in fails:
    print("  -", item)
sys.exit(1 if fails else 0)
