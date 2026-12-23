"""A form that also carries an XFA copy of itself loses that copy when filled.

IRS forms, among many government forms, hold their fields twice: as ordinary
PDF form fields, and as an XFA form with its own copy of every value.
Acrobat, Reader and Edge read the XFA copy when there is one. Platen PDF -
like MuPDF, Chrome and most other viewers - fills the ordinary fields, so a
W-9 filled in here showed blank in Acrobat: the XFA copy still held the
empty values it came with.

Once the ordinary fields have been changed the XFA copy is stale, so it goes,
and every viewer then reads the same fields. pdftk's drop_xfa and iText's
removeXfaForm do the same. A form whose fields are never touched keeps it.
"""
import csv
import io
import os
import sys

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))

import sandbox  # noqa: E402

import pymupdf as fitz  # noqa: E402

from backend import forms  # noqa: E402
from backend.api import Api  # noqa: E402

FORM = os.path.join(sandbox.DIR, "hybrid.pdf")
fails = []

DATASETS = (b'<xfa:datasets xmlns:xfa="http://www.xfa.org/schema/xfa-data/1.0/">'
            b'<xfa:data><topmostSubform><name/><account/></topmostSubform>'
            b'</xfa:data></xfa:datasets>')


def check(label, got, want):
    ok = want(got) if callable(want) else got == want
    if not ok:
        fails.append((label, got))
    print("  %s %-60s %r" % ("ok  " if ok else "BUG ", label, got), flush=True)


def stream(doc, data):
    xref = doc.get_new_xref()
    doc.update_object(xref, "<<>>")
    doc.update_stream(xref, data)
    return xref


def build(path, separate=True):
    """The form, its dictionary a separate object as in the IRS's own files,
    or written into the catalogue as PyMuPDF writes it."""
    doc = fitz.open()
    doc.new_page(width=612, height=792)
    forms.add_field(doc, 0, "text", [72, 100, 400, 122], "name")
    forms.add_field(doc, 0, "text", [72, 140, 400, 162], "account")
    forms.add_field(doc, 0, "checkbox", [72, 180, 88, 196], "agreed")
    template = stream(doc, b"<template/>")
    datasets = stream(doc, DATASETS)
    xfa = "[(template) %d 0 R (datasets) %d 0 R]" % (template, datasets)
    catalog = doc.pdf_catalog()
    kind, value = doc.xref_get_key(catalog, "AcroForm")
    assert kind == "dict", (kind, value)
    if separate:
        acro = doc.get_new_xref()
        doc.update_object(acro, value)
        doc.xref_set_key(catalog, "AcroForm", "%d 0 R" % acro)
        doc.xref_set_key(acro, "XFA", xfa)
    else:
        doc.xref_set_key(catalog, "AcroForm/XFA", xfa)
    doc.save(path)
    doc.close()


def has_xfa(doc):
    kind, value = doc.xref_get_key(doc.pdf_catalog(), "AcroForm")
    if kind == "xref":
        return doc.xref_get_key(int(value.split()[0]), "XFA")[0] != "null"
    return doc.xref_get_key(doc.pdf_catalog(), "AcroForm/XFA")[0] != "null"


def widget_xref(doc, name):
    return next(w.xref for w in doc[0].widgets() if w.field_name == name)


def saved(api, tag):
    path = os.path.join(sandbox.DIR, "saved-%s.pdf" % tag)
    api._session.save(path)
    return fitz.open(path)


build(FORM)

print("== the form as it comes ==")
with fitz.open(FORM) as doc:
    check("it carries an XFA copy", has_xfa(doc), True)

print("")
print("== opened and saved untouched, it keeps it ==")
api = Api()
api.open_path(FORM)
with saved(api, "untouched") as doc:
    check("still has its XFA copy", has_xfa(doc), True)

print("")
print("== typing into a field ==")
x = widget_xref(api._session.doc, "name")
check("the value is accepted", api.form_set_widget(0, x, "Galvanize Holdings")["ok"], True)
with saved(api, "typed") as doc:
    check("the stale XFA copy is gone", has_xfa(doc), False)
    check("the value is in the field",
          next(w.field_value for w in doc[0].widgets() if w.field_name == "name"),
          "Galvanize Holdings")
    check("the rest of the form is still a form", doc.is_form_pdf, lambda n: bool(n))
    check("its other fields are all still there",
          sorted(w.field_name for w in doc[0].widgets()), ["account", "agreed", "name"])

print("")
print("== undo puts it back exactly ==")
api.undo()
with saved(api, "undone") as doc:
    check("the XFA copy is back", has_xfa(doc), True)
    check("and the field is empty again",
          next(w.field_value for w in doc[0].widgets() if w.field_name == "name"),
          lambda v: not v)

print("")
print("== every other way of changing a field ==")
cases = []


def tick(a):
    return a.form_set_widget(0, widget_xref(a._session.doc, "agreed"), True)


def by_name(a):
    return a.form_set(0, "account", "ACCT-7781")


def many(a):
    return a.form_set_many([{"page": 0, "name": "account", "value": "A-1"}])


def add(a):
    return a.form_add(0, "text", [72, 220, 400, 242], "added")


def delete(a):
    return a.form_delete(0, "account")


def from_csv(a):
    sheet = os.path.join(sandbox.DIR, "values.csv")
    with open(sheet, "w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["page", "field", "type", "value"])
        writer.writerow([1, "name", "text", "From a sheet"])
    with fitz.open(FORM) as doc:
        forms.import_csv(doc, sheet)
        return {"ok": True, "xfa": has_xfa(doc)}


for label, action in [("ticking a box", tick), ("setting a field by name", by_name),
                      ("setting several at once", many), ("adding a field", add),
                      ("deleting a field", delete)]:
    fresh = Api()
    fresh.open_path(FORM)
    result = action(fresh)
    with saved(fresh, label.split()[0]) as doc:
        check(label + " drops it", (result.get("ok"), has_xfa(doc)), (True, False))

result = from_csv(None)
check("importing values from a sheet drops it", (result["ok"], result["xfa"]), (True, False))

print("")
print("== a form whose dictionary sits in the catalogue ==")
INLINE = os.path.join(sandbox.DIR, "hybrid-inline.pdf")
build(INLINE, separate=False)
with fitz.open(INLINE) as doc:
    check("it carries an XFA copy too", has_xfa(doc), True)
fresh = Api()
fresh.open_path(INLINE)
fresh.form_set(0, "name", "Inline")
with saved(fresh, "inline") as doc:
    check("filling it drops the copy there as well", has_xfa(doc), False)
    check("and keeps the value",
          next(w.field_value for w in doc[0].widgets() if w.field_name == "name"), "Inline")

print("")
print("== a refused change leaves it alone ==")
fresh = Api()
fresh.open_path(FORM)
refused = fresh.form_set(0, "no such field", "x")
with saved(fresh, "refused") as doc:
    check("the change is refused", refused["ok"], False)
    check("and the XFA copy is still there", has_xfa(doc), True)

print("")
print("RESULT:", "PASS" if not fails else "FAIL")
for item in fails:
    print("  -", item)
sys.exit(1 if fails else 0)
