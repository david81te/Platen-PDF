"""The bridge the UI calls into.

Every method returns {"ok": True, "data": ...} or {"ok": False, "error": "..."}
so the front end has one uniform shape to handle.
"""
from __future__ import annotations

import functools
import os
import threading
import traceback

import pymupdf as fitz

from . import (account, annots, boxes as tickboxes, compare as comparison,
               convert, decorate,
               forms, pages, prefs as preferences, printing, security,
               shell_integration, signatures, sync as syncing, textedit,
               updates, version)
from .session import NoDocument, PdfError, Session

PDF_TYPES = ("PDF files (*.pdf)",)
IMAGE_TYPES = ("Image files (*.png;*.jpg;*.jpeg;*.bmp;*.gif;*.tif;*.tiff)",)
ANY_INPUT = ("Documents (*.pdf;*.doc;*.docx;*.rtf;*.txt;*.xls;*.xlsx;*.csv;"
             "*.ppt;*.pptx;*.png;*.jpg;*.jpeg;*.tif;*.tiff;*.bmp)",)


# pywebview runs every call from JavaScript on its own thread, so two endpoints
# can reach the same fitz.Document at once. When one of them swaps the document
# out mid-call, PyMuPDF answers the other with "document closed" - which is
# exactly the intermittent failure this lock removes. Serialising the whole
# surface costs concurrency we were never able to use safely: the document is a
# single mutable object and the undo stack assumes one writer at a time.
#
# Re-entrant because a few endpoints legitimately call one another - save()
# delegates to save_as(), and a plain Lock would deadlock on that.
_LOCK = threading.RLock()


def endpoint(fn=None, *, locked=True):
    """Expose a method to the window. `locked=False` is for calls that touch no
    document and may wait on the network: holding the lock through a slow
    connection would freeze every other button for as long as it took."""
    if fn is None:
        return functools.partial(endpoint, locked=locked)

    @functools.wraps(fn)
    def wrapper(self, *args, **kwargs):
        try:
            if not locked:
                return {"ok": True, "data": fn(self, *args, **kwargs)}
            with _LOCK:
                return {"ok": True, "data": fn(self, *args, **kwargs)}
        except (PdfError, NoDocument, ValueError) as exc:
            return {"ok": False, "error": str(exc)}
        except Exception as exc:  # unexpected: log for diagnosis, report cleanly
            traceback.print_exc()
            return {"ok": False, "error": type(exc).__name__ + ": " + str(exc)}
    return wrapper


def _color(value, default=(0, 0, 0)):
    if value is None:
        return default
    if isinstance(value, (list, tuple)) and len(value) >= 3:
        return tuple(max(0.0, min(1.0, float(c))) for c in value[:3])
    return default


def _maybe_color(value):
    return None if value is None else _color(value)


def _turn(geometry, matrix):
    """Rects ([x0, y0, x1, y1]) and points ([x, y]), however nested, through `matrix`."""
    if isinstance(geometry, (list, tuple)):
        if len(geometry) in (2, 4) and all(isinstance(v, (int, float)) for v in geometry):
            if len(geometry) == 4:
                box = fitz.Rect(geometry) * matrix
                return [box.x0, box.y0, box.x1, box.y1]
            point = fitz.Point(geometry) * matrix
            return [point.x, point.y]
        return [_turn(part, matrix) for part in geometry]
    return geometry


# The window draws a page as it is shown, turned by its /Rotate; PyMuPDF
# places and reports everything in the page's unrotated coordinates. On a
# turned page - most scanned landscape pages - every highlight, shape, note,
# field, link and signature therefore landed somewhere other than where it was
# drawn, and every search hit was highlighted somewhere else. So geometry is
# turned here, at the boundary, both ways, and the modules behind it keep
# working in the coordinates PyMuPDF uses. The text layout does the same.

def _page_geometry(page: fitz.Page, geometry):
    """From the window's coordinates to the page's."""
    return _turn(geometry, page.derotation_matrix) if page.rotation else geometry


def _shown_geometry(page: fitz.Page, geometry):
    """From the page's coordinates to the window's."""
    return _turn(geometry, page.rotation_matrix) if page.rotation else geometry


def _shown_items(page: fitz.Page, items, *keys):
    """Turn the named geometry fields of each dict in a listing."""
    for item in items:
        for key in keys:
            if item.get(key):
                item[key] = _shown_geometry(page, item[key])
    return items


def window_title(name=None) -> str:
    """What the title bar and the taskbar say: the document in front, then us.

    Windows' own order ("Report.pdf - Platen PDF"), so a row of taskbar
    buttons, Alt+Tab and the taskbar preview tell documents apart by name.
    """
    name = " ".join(str(name or "").split())[:200]
    return "%s - %s" % (name, version.APP_NAME) if name else version.APP_NAME


class Api:
    # pywebview walks the public attributes of this object to build its JS
    # bridge. Anything public that points at the native window recurses through
    # the WebView2 COM tree and kills the bridge entirely, so all state is
    # private and only the @endpoint methods are exposed.

    def __init__(self):
        self._docs = [Session()]
        self._active = 0
        self._window = None
        self._startup_paths = []
        self._comparison = None      # last comparison result, kept for the UI
        self._title = version.APP_NAME
        self._maximised = False
        self._presenting = False
        self._was_maximised = False
        self._screen_lock = threading.Lock()

    def attach_window(self, window):
        self._window = window
        # Remembered so leaving full screen can put the window back as it was:
        # pywebview always comes back from full screen as a normal window.
        window.events.maximized += lambda: setattr(self, "_maximised", True)
        window.events.restored += lambda: setattr(self, "_maximised", False)

    @endpoint(locked=False)
    def present(self, on=True):
        """Full screen for presenting, and back to the window as it was.

        The page draws the presentation itself; this only takes the window's
        frame, caption and taskbar away and gives them back. Leaving puts a
        maximised window back maximised and repaints the caption, which
        pywebview leaves in Windows' colours.
        """
        on = bool(on)
        with self._screen_lock:
            if self._window is None or on == self._presenting:
                return {"on": self._presenting}
            from . import titlebar
            if on:
                self._was_maximised = self._maximised
                titlebar.presenting = True
                self._presenting = True
                self._window.toggle_fullscreen()
            else:
                self._presenting = False
                self._window.toggle_fullscreen()
                titlebar.presenting = False
                if self._was_maximised:
                    self._window.maximize()
                titlebar.paint()
            return {"on": self._presenting}

    @endpoint(locked=False)
    def window_title(self, name=None):
        """Name the document in front on the title bar and the taskbar.

        The window was created as plain "Platen PDF" and nothing ever renamed
        it, so every open document looked the same from the taskbar. The page
        calls this whenever the document in front changes; no name puts the
        plain title back.
        """
        title = window_title(name)
        if self._window is not None and title != self._title:
            self._window.set_title(title)
        self._title = title
        return title

    # Every endpoint works against whichever tab is in front. Exposing this as
    # a property means the rest of the class needed no changes when multiple
    # documents arrived.
    @property
    def _session(self) -> Session:
        return self._docs[self._active]

    def _session_for(self, tab=None) -> Session:
        """The document a particular tab is holding.

        Reading is allowed from any tab, because two can be on screen at once
        once the window is split, and the pane that is not in front still has
        to be drawn. Changing anything still goes through _session: edits
        belong to the pane with the tools in it, which is the active tab.
        """
        if tab is None:
            return self._session
        index = int(tab)
        if index < 0 or index >= len(self._docs):
            raise PdfError("That tab is no longer open.")
        return self._docs[index]

    def _tab_state(self) -> dict:
        tabs = []
        for index, session in enumerate(self._docs):
            info = session.info()
            tabs.append({
                "index": index,
                "name": info.get("name") if info.get("open") else "Empty",
                "open": bool(info.get("open")),
                "dirty": bool(info.get("dirty")),
                "page_count": info.get("page_count", 0),
                "path": info.get("path"),
                "active": index == self._active,
            })
        return {"tabs": tabs, "active": self._active}

    def _slot_for_new_document(self) -> int:
        """Reuse the front tab when it is empty, otherwise start a new one."""
        if self._session.doc is None:
            return self._active
        self._docs.append(Session())
        self._active = len(self._docs) - 1
        return self._active

    # ---- dialogs --------------------------------------------------------

    def _dialog(self, kind, **kwargs):
        if self._window is None:
            raise PdfError("The window is not ready yet.")
        import webview
        result = self._window.create_file_dialog(kind, **kwargs)
        if not result:
            return None
        if isinstance(result, (list, tuple)):
            return list(result)
        return [result]

    def _ask_open(self, multiple=False, types=PDF_TYPES):
        import webview
        return self._dialog(webview.OPEN_DIALOG, allow_multiple=multiple,
                            file_types=types)

    def _ask_save(self, filename, types=PDF_TYPES):
        import webview
        found = self._dialog(webview.SAVE_DIALOG, save_filename=filename,
                             file_types=types)
        return found[0] if found else None

    def _ask_folder(self):
        import webview
        found = self._dialog(webview.FOLDER_DIALOG)
        return found[0] if found else None

    def _default_name(self, extension: str) -> str:
        base = self._session.path or "Document.pdf"
        return os.path.splitext(os.path.basename(base))[0] + extension

    # ---- document -------------------------------------------------------

    @endpoint
    def ping(self):
        return {"ready": True, "ocr": convert.ocr_status()}

    @endpoint
    def prefs(self):
        return preferences.all()

    @endpoint
    def set_pref(self, key, value):
        return preferences.set(key, value)

    @endpoint
    def about(self):
        return version.about()

    @endpoint
    def default_app_status(self):
        return shell_integration.status()

    @endpoint
    def register_file_types(self):
        state = shell_integration.register()
        state["settings_opened"] = shell_integration.open_default_apps_settings()
        return state

    @endpoint
    def unregister_file_types(self):
        return shell_integration.unregister()

    @endpoint
    def pending_open(self):
        """Files passed on the command line, claimed once by the UI."""
        paths, self._startup_paths = self._startup_paths, []
        return {"path": paths[0] if paths else None, "paths": paths}

    @endpoint
    def open_dialog(self):
        chosen = self._ask_open(multiple=True, types=ANY_INPUT)
        if not chosen:
            return {"cancelled": True}
        opened = None
        for path in chosen:
            self._slot_for_new_document()
            opened = self._open_any(path)
            if opened.get("needs_password"):
                break
        return opened

    @endpoint
    def open_path(self, path, password=None):
        # Opening the same file twice gives two tabs of one document, each
        # with its own undo history, and whichever is saved last quietly wins.
        # Switching to the one already open is what people mean.
        if password is None:
            existing = self._tab_showing(path)
            if existing is not None:
                self._active = existing
                return {**self._session.info(), "already_open": True,
                        "tabs": self._tab_state()}
            self._slot_for_new_document()
        elif self._session.doc is not None and self._tab_showing(path) != self._active:
            # The password arrives after its question; if another document has
            # opened in front meanwhile - several reopening after an update -
            # this one must not land on top of it.
            self._slot_for_new_document()
        return self._open_any(path, password)

    def _tab_showing(self, path) -> int | None:
        """The tab already showing this file, if any."""
        try:
            wanted = os.path.normcase(os.path.abspath(path))
        except (TypeError, ValueError):
            return None
        for index, session in enumerate(self._docs):
            if not session.path:
                continue
            if os.path.normcase(os.path.abspath(session.path)) == wanted:
                return index
        return None

    # ---- tabs -----------------------------------------------------------

    def unsaved(self) -> list[dict]:
        """Tabs with changes that would be lost. Plain method, not an endpoint.

        Takes the lock anyway: it reads every open document, and the window's
        close handler calls it while whatever the user last did may still be
        running. Reading a document that another thread is in the middle of
        replacing is the same fault as saving one.
        """
        with _LOCK:
            out = []
            for index, session in enumerate(self._docs):
                info = session.info()
                if info.get("open") and info.get("dirty"):
                    out.append({"index": index, "name": info.get("name"),
                                "path": info.get("path")})
            return out

    def save_all(self) -> dict:
        """Save every changed tab, asking for a location where there is none."""
        # Writes every open document; one lock for the whole run so a
        # tab cannot be swapped out between the file and the next.
        with _LOCK:
            saved, skipped = [], []
            keep = self._active
            try:
                for item in self.unsaved():
                    self._active = item["index"]
                    if self._session.path:
                        self._session.save()
                        saved.append(item["name"])
                        continue
                    target = self._ask_save(self._default_name(".pdf"))
                    if not target:
                        skipped.append(item["name"])
                        continue
                    self._session.save(target)
                    saved.append(os.path.basename(target))
            finally:
                self._active = min(keep, len(self._docs) - 1)
            return {"saved": saved, "skipped": skipped}

    @endpoint
    def unsaved_list(self):
        return {"tabs": self.unsaved()}

    @endpoint
    def save_all_tabs(self):
        return self.save_all()

    # ---- comparing two documents ---------------------------------------

    def _run_comparison(self, older, newer, visual, label, front_is_older=False):
        result = comparison.compare(older, newer, visual=bool(visual))
        result["against"] = label
        # Which side of each page pair is the document in front: the window
        # marks that one, and so does marking up.
        result["front"] = "left" if front_is_older else "right"
        self._comparison = result
        self._comparison_with = self._session
        return result

    @endpoint
    def compare_tab(self, other_index, visual=True, older="other"):
        """Compare the front document with another open tab."""
        other_index = int(other_index)
        if other_index < 0 or other_index >= len(self._docs):
            raise PdfError("That tab is no longer open.")
        if other_index == self._active:
            raise PdfError("Choose a different tab to compare against.")
        other = self._docs[other_index]
        current = self._session.require()
        name = other.info().get("name") or "the other tab"
        if older == "other":
            return self._run_comparison(other.require(), current, visual, name)
        return self._run_comparison(current, other.require(), visual, name, True)

    @endpoint
    def compare_file(self, visual=True, older="other"):
        """Compare the front document with a file on disk."""
        chosen = self._ask_open(types=PDF_TYPES)
        if not chosen:
            return {"cancelled": True}
        other = fitz.open(chosen[0])
        if other.needs_pass:
            other.close()
            raise PdfError("That file is password protected. Open it in a tab first.")
        try:
            current = self._session.require()
            name = os.path.basename(chosen[0])
            if older == "other":
                return self._run_comparison(other, current, visual, name)
            return self._run_comparison(current, other, visual, name, True)
        finally:
            other.close()

    @endpoint
    def compare_result(self):
        return self._comparison or {"pages": [], "summary": None}

    @endpoint
    def compare_clear(self):
        self._comparison = None
        return {"ok": True}

    @endpoint
    def compare_markup(self):
        """Highlight the differences on the front document."""
        if not self._comparison:
            raise PdfError("Run a comparison first.")
        if getattr(self, "_comparison_with", self._session) is not self._session:
            raise PdfError("That comparison was made with another document in front. "
                           "Compare again from this one.")
        with self._session.change() as doc:
            return comparison.mark_up(doc, self._comparison,
                                      side=self._comparison.get("front", "right"))

    @endpoint
    def tab_list(self):
        return self._tab_state()

    @endpoint
    def tab_switch(self, index):
        index = int(index)
        if index < 0 or index >= len(self._docs):
            raise PdfError("That tab is no longer open.")
        self._active = index
        return {**self._tab_state(), "info": self._session.info()}

    @endpoint
    def tab_close(self, index):
        index = int(index)
        if index < 0 or index >= len(self._docs):
            raise PdfError("That tab is no longer open.")
        self._docs[index].close()
        self._docs.pop(index)
        if not self._docs:                      # always keep one empty slot
            self._docs.append(Session())
        self._active = min(self._active if index > self._active
                           else max(0, self._active - 1), len(self._docs) - 1)
        return {**self._tab_state(), "info": self._session.info()}

    @endpoint
    def tab_new(self):
        self._docs.append(Session())
        self._active = len(self._docs) - 1
        return self._tab_state()

    @endpoint
    def merge_tab(self, source_index, at=None):
        """Merge another open tab into the front one."""
        source_index = int(source_index)
        if source_index < 0 or source_index >= len(self._docs):
            raise PdfError("That tab is no longer open.")
        if source_index == self._active:
            raise PdfError("Choose a different tab to merge from.")
        other = self._docs[source_index].require()
        with self._session.change() as doc:
            return pages.merge_document(doc, other, None if at is None else int(at))

    def _open_any(self, path, password=None):
        extension = os.path.splitext(path)[1].lower()
        if extension and extension != ".pdf":
            built = convert.from_files([path])
            info = self._session.adopt(built, path=None)
            info["converted_from"] = os.path.basename(path)
            return info
        try:
            return self._session.open(path, password)
        except PdfError as exc:
            if str(exc) != "PASSWORD_REQUIRED":
                raise
            # Reported rather than raised so the UI can ask for the password
            # instead of showing an error the user cannot act on.
            return {"open": False, "needs_password": True, "path": path,
                    "name": os.path.basename(path),
                    "wrong_password": bool(password)}

    @endpoint
    def close_doc(self):
        self._session.close()
        return {"open": False, **self._tab_state()}

    @endpoint
    def doc_info(self, tab=None):
        return self._session_for(tab).info()

    @endpoint
    def render(self, index, zoom=1.0, tab=None):
        return self._session_for(tab).render(int(index), float(zoom))

    @endpoint
    def thumbs(self, start=0, count=20, width=150, tab=None):
        return self._session_for(tab).thumbnails(
            int(start), int(count), int(width))

    @endpoint
    def page_sizes(self, tab=None):
        return self._session_for(tab).page_sizes()

    def save(self):
        """Save, falling back to Save As when there is no path yet.

        Not wrapped in @endpoint: it returns whatever save_as already built, so
        a failure there surfaces as its own message rather than a KeyError.

        It still has to take the lock by hand, and for a long time it did not.
        That made save the only mutating call on the whole surface running
        unguarded, so a save overlapping a render or a page operation could
        find the document swapped underneath it and fail with "document
        closed" - the intermittent test failure that kept being written off as
        a flake. The lock is re-entrant, so delegating to save_as below simply
        re-enters it.
        """
        with _LOCK:
            if not self._session.path:
                return self.save_as()
            try:
                return {"ok": True, "data": self._session.save()}
            except (PdfError, NoDocument, ValueError) as exc:
                return {"ok": False, "error": str(exc)}
            except Exception as exc:
                traceback.print_exc()
                return {"ok": False, "error": type(exc).__name__ + ": " + str(exc)}

    @endpoint
    def save_as(self):
        target = self._ask_save(self._default_name(".pdf"))
        if not target:
            return {"cancelled": True}
        return self._session.save(target)

    @endpoint
    def undo(self):
        return self._session.undo()

    @endpoint
    def redo(self):
        return self._session.redo()

    @endpoint
    def search(self, query, match_case=False):
        found = self._session.search(query, bool(match_case))
        doc = self._session.require()
        for hit in found.get("hits", []):
            hit["rect"] = _shown_geometry(doc[hit["page"]], hit["rect"])
        return found

    @endpoint
    def outline(self):
        return self._session.outline()

    @endpoint
    def set_outline(self, items):
        return self._session.set_outline(items or [])

    @endpoint
    def set_metadata(self, fields):
        return self._session.set_metadata(fields or {})

    # ---- text editing ---------------------------------------------------

    @endpoint
    def text_layout(self, index):
        return textedit.layout(self._session.page(int(index)))

    @endpoint
    def edit_span(self, span_id, text):
        with self._session.change() as doc:
            result = textedit.edit_span(doc, span_id, text)
        self._session.reload()
        return result

    @endpoint
    def edit_block(self, block_id, text):
        with self._session.change() as doc:
            result = textedit.edit_block(doc, block_id, text)
        self._session.reload()
        return result

    @endpoint
    def delete_text(self, index, rect):
        with self._session.change() as doc:
            result = textedit.delete_region(doc, int(index),
                                            _page_geometry(doc[int(index)], rect))
        self._session.reload()        # its annotations were set aside and put back
        return result

    @endpoint
    def add_text(self, index, rect, text, font="Calibri", size=11, color=None,
                 align="left", bold=False, italic=False):
        with self._session.change() as doc:
            result = textedit.add_text(doc, int(index), _page_geometry(doc[int(index)], rect),
                                       text, font_name=font,
                                       size=float(size), color=_color(color),
                                       align=align, bold=bool(bold), italic=bool(italic))
        self._session.reload()
        return result

    @endpoint
    def replace_all(self, find, replace, match_case=True):
        with self._session.change() as doc:
            result = textedit.replace_all(doc, find, replace, bool(match_case))
        self._session.reload()
        return result

    # ---- pages ----------------------------------------------------------

    def _page(self, index, tab=None) -> fitz.Page:
        return self._session_for(tab).require()[int(index)]

    def _mutate(self, fn, *args, **kwargs):
        with self._session.change() as doc:
            return fn(doc, *args, **kwargs)

    @endpoint
    def page_rotate(self, indices, degrees=90):
        return self._mutate(pages.rotate, indices, int(degrees))

    @endpoint
    def page_delete(self, indices):
        return self._mutate(pages.delete, indices)

    @endpoint
    def page_insert(self, at, paper="letter", landscape=False):
        return self._mutate(pages.insert_blank, int(at), paper, bool(landscape))

    @endpoint
    def page_move(self, source, target):
        return self._mutate(pages.move, int(source), int(target))

    @endpoint
    def page_reorder(self, order):
        return self._mutate(pages.reorder, [int(i) for i in order])

    @endpoint
    def page_duplicate(self, indices):
        return self._mutate(pages.duplicate, indices)

    @endpoint
    def page_crop(self, index, rect):
        return self._mutate(pages.crop, int(index),
                            _page_geometry(self._page(index), rect))

    @endpoint
    def page_reset_crop(self, index):
        return self._mutate(pages.reset_crop, int(index))

    @endpoint
    def page_extract(self, indices, remove=False, save_copy=True, open_tab=True):
        """Pull pages out, optionally deleting them and showing them in a tab."""
        source = self._session.require()
        wanted = sorted({int(i) for i in indices})
        target = None
        if save_copy:
            target = self._ask_save(self._default_name("_extract.pdf"))
            if not target:
                return {"cancelled": True}

        built, summary = pages.extract(source, wanted, target)

        if remove:
            if len(wanted) >= source.page_count:
                built.close()
                raise PdfError("Those are all the pages; the document would be empty.")
            with self._session.change():
                pages.delete(source, wanted)
        summary["removed"] = bool(remove)

        if open_tab:
            self._slot_for_new_document()
            info = self._session.adopt(built, path=target,
                                       dirty=target is None)
            summary["tab"] = self._active
            summary["info"] = info
        else:
            built.close()
        return summary

    @endpoint
    def page_merge(self, at=None):
        chosen = self._ask_open(multiple=True, types=ANY_INPUT)
        if not chosen:
            return {"cancelled": True}
        return self._mutate(pages.merge, chosen, None if at is None else int(at))

    @endpoint
    def page_split(self, mode="every", size=1, ranges=""):
        folder = self._ask_folder()
        if not folder:
            return {"cancelled": True}
        stem = os.path.splitext(os.path.basename(self._session.path or "document"))[0]
        return pages.split(self._session.require(), folder, mode, int(size), ranges, stem)

    # ---- annotations ----------------------------------------------------

    @endpoint
    def annot_markup(self, index, kind, rects, color=None, author="", note="",
                     snap=True):
        default = (1.0, 0.92, 0.23) if kind == "highlight" else (0.85, 0.1, 0.1)
        return self._mutate(annots.add_markup, int(index), kind,
                            _page_geometry(self._page(index), rects),
                            _color(color, default), author, note, bool(snap))

    @endpoint
    def annot_note(self, index, point, text, author=""):
        return self._mutate(annots.add_note, int(index),
                            _page_geometry(self._page(index), point), text, author)

    @endpoint
    def annot_textbox(self, index, rect, text, size=11, color=None, fill=None,
                      border=None, align=0):
        return self._mutate(annots.add_textbox, int(index),
                            _page_geometry(self._page(index), rect), text,
                            float(size), _color(color), _maybe_color(fill),
                            _maybe_color(border), int(align))

    @endpoint
    def annot_shape(self, index, kind, points, color=None, fill=None,
                    width=1.5, opacity=1.0):
        return self._mutate(annots.add_shape, int(index), kind,
                            _page_geometry(self._page(index), points),
                            _color(color, (0.85, 0.1, 0.1)), _maybe_color(fill),
                            float(width), float(opacity))

    @endpoint
    def annot_ink(self, index, strokes, color=None, width=2.0, opacity=1.0):
        return self._mutate(annots.add_ink, int(index),
                            _page_geometry(self._page(index), strokes),
                            _color(color, (0.85, 0.1, 0.1)), float(width),
                            float(opacity))

    @endpoint
    def annot_stamp(self, index, rect, label="approved", color=None):
        return self._mutate(annots.add_stamp, int(index),
                            _page_geometry(self._page(index), rect), label,
                            _color(color, (0.1, 0.5, 0.15)))

    @endpoint
    def annot_image(self, index, rect):
        chosen = self._ask_open(types=IMAGE_TYPES)
        if not chosen:
            return {"cancelled": True}
        return self._mutate(annots.add_image, int(index),
                            _page_geometry(self._page(index), rect), chosen[0])

    @endpoint
    def annot_list(self, index, tab=None):
        return _shown_items(self._page(index, tab),
                            annots.listing(self._session_for(tab).require(), int(index)),
                            "rect", "points")

    @endpoint
    def annot_update(self, index, annot_id, rect=None, content=None, color=None,
                     fill=None, opacity=None, author=None):
        if rect is not None:
            rect = _page_geometry(self._page(index), rect)
        result = self._mutate(annots.update, int(index), int(annot_id), rect, content,
                              _maybe_color(color), _maybe_color(fill),
                              None if opacity is None else float(opacity), author)
        if isinstance(result, dict) and result.get("points"):
            result["points"] = _shown_geometry(self._page(index), result["points"])
        return result

    @endpoint
    def annot_line_points(self, index, annot_id, points):
        """Reshape a line or arrow. The annotation is rebuilt, so the id changes."""
        result = self._mutate(annots.update_line, int(index), int(annot_id),
                              _page_geometry(self._page(index), points))
        if result.get("points"):
            result["points"] = _shown_geometry(self._page(index), result["points"])
        return result

    @endpoint
    def annot_delete(self, index, annot_id):
        return self._mutate(annots.delete, int(index), int(annot_id))

    @endpoint
    def annot_flatten(self, include_forms=False):
        result = self._mutate(annots.flatten, True, bool(include_forms))
        self._session.reload()
        return result

    @endpoint
    def link_list(self, index, tab=None):
        # Already as shown: MuPDF reports links through the page's turn,
        # though it takes them, like everything else, unturned.
        # A tab can be named so a presentation keeps to its own document.
        return annots.links(self._session_for(tab).require(), int(index))

    @endpoint
    def link_add(self, index, rect, uri="", target_page=None):
        return self._mutate(annots.add_link, int(index),
                            _page_geometry(self._page(index), rect), uri,
                            None if target_page is None else int(target_page))

    @endpoint
    def link_delete(self, index, link_index):
        return self._mutate(annots.delete_link, int(index), int(link_index))

    # ---- printing --------------------------------------------------------

    @endpoint
    def printers(self):
        return printing.printers()

    @endpoint
    def print_document(self, printer=None, pages="", copies=1, destination=None,
                       subset="all", reverse=False, collate=True,
                       orientation="auto", per_sheet=1, duplex="none",
                       colour=True, scale="fit"):
        # require() raises the same "no document" that every other endpoint
        # gives, rather than a confusing one from inside the printer code.
        doc = self._session.require()
        # Check the page range before anything else. Asking someone to pick a
        # file name and only then telling them their range was wrong wastes
        # the one step that needed their attention.
        chosen_pages = printing.parse_range(pages, doc.page_count)
        if not chosen_pages:
            raise PdfError("That page range does not include any pages of "
                           "this document.")
        if not printing.apply_subset(chosen_pages, subset):
            raise PdfError("That selection has no %s-numbered pages in it."
                           % ("odd" if subset == "odd" else "even"))
        chosen = printer or printing.printers().get("default")
        if chosen and not destination and printing.needs_destination(chosen):
            # Microsoft Print to PDF and friends write a file rather than
            # printing, and refuse to start without knowing where. Ask for it
            # here so the person sees a normal Save dialog instead of a driver
            # error, and treat cancelling as cancelling rather than failure.
            destination = self._ask_save(self._default_name(".pdf"))
            if not destination:
                return {"cancelled": True}
        return printing.print_document(
            doc, chosen, pages, copies,
            title=self._default_name(".pdf") or "Platen PDF",
            destination=destination, subset=subset, reverse=bool(reverse),
            collate=bool(collate), orientation=orientation,
            per_sheet=int(per_sheet or 1), duplex=duplex,
            colour=bool(colour), scale=scale)

    # ---- the optional account -------------------------------------------
    # None of this is required. Everything above works signed out; this exists
    # so the same signatures appear on the phone.

    @endpoint
    def account_status(self):
        return account.status()

    @endpoint
    def account_request_code(self, email):
        return account.request_code(email)

    @endpoint
    def account_verify_code(self, email, code):
        result = account.verify_code(email, code)
        # Signing in is only useful if the signatures actually arrive, so do
        # the first sync here rather than making them find a button.
        try:
            result["sync"] = syncing.sync()
        except Exception as exc:                      # noqa: BLE001
            result["sync"] = {"problems": [str(exc)]}
        return result

    @endpoint
    def account_sign_out(self):
        return account.sign_out()

    @endpoint
    def sync_now(self):
        return syncing.sync()

    @endpoint
    def sync_status(self):
        return syncing.status()

    # ---- update notices --------------------------------------------------

    @endpoint(locked=False)
    def update_check(self, force=False):
        return updates.check(bool(force))

    @endpoint(locked=False)
    def update_should_mention(self):
        return updates.should_mention()

    @endpoint(locked=False)
    def update_dismiss(self, tag):
        return updates.dismiss(tag)

    @endpoint(locked=False)
    def update_set_enabled(self, on):
        return updates.set_enabled(bool(on))

    @endpoint(locked=False)
    def update_download(self):
        return updates.start_download()

    @endpoint(locked=False)
    def update_progress(self):
        return updates.progress()

    @endpoint(locked=False)
    def update_open_page(self):
        os.startfile(updates.RELEASES_PAGE)
        return {"opened": updates.RELEASES_PAGE}

    @endpoint
    def update_install(self):
        """Close, install the downloaded update, and reopen what was open."""
        if self.unsaved():
            raise ValueError("Save your changes before updating.")
        # The tab in front is reopened last, so it is in front again after.
        order = [i for i in range(len(self._docs)) if i != self._active] + [self._active]
        reopen = [self._docs[i].path for i in order
                  if self._docs[i].doc is not None and self._docs[i].path]
        updates.launch_installer(reopen)
        if self._window is not None:
            # After this call has answered, so the window hears it worked.
            threading.Timer(0.5, self._window.destroy).start()
        return {"closing": True}

    # ---- signatures -----------------------------------------------------

    @endpoint
    def sig_list(self):
        return signatures.listing()

    @endpoint
    def sig_fonts(self):
        return signatures.fonts()

    @endpoint
    def sig_typed_preview(self, text, font_id):
        import base64 as _b64
        data = signatures.render_typed(text, font_id)
        return {"image": "data:image/png;base64," + _b64.b64encode(data).decode()}

    @endpoint
    def sig_add_typed(self, text, font_id, name="", role=""):
        return signatures.add_typed(text, font_id, name, role)

    @endpoint
    def sig_add_dialog(self, name, role="", drop_background=True):
        chosen = self._ask_open(types=IMAGE_TYPES)
        if not chosen:
            return {"cancelled": True}
        return signatures.add(chosen[0], name, role, bool(drop_background))

    @endpoint
    def sig_add_data(self, data_url, name, role="", drop_background=True):
        return signatures.add(data_url, name, role, bool(drop_background))

    @endpoint
    def sig_rename(self, identifier, name, role=""):
        return signatures.rename(identifier, name, role)

    @endpoint
    def sig_delete(self, identifier):
        return signatures.remove(identifier)

    @endpoint
    def sig_place(self, index, identifier, rect, date_text="", flatten=False):
        with self._session.change() as doc:
            page = doc[int(index)]
            # The date goes to the right of the signature as the page is shown.
            beside = [rect[2] + 8, rect[1], rect[2] + 160, rect[3]]
            result = signatures.place_dated(doc, int(index), identifier,
                                            _page_geometry(page, rect), date_text,
                                            date_rect=_page_geometry(page, beside),
                                            flatten=bool(flatten))
            if result.get("rect"):
                result["rect"] = _shown_geometry(doc[int(index)], result["rect"])
        if date_text:
            self._session.reload()
        return result

    # ---- forms ----------------------------------------------------------

    @endpoint
    def form_list(self, index=None, tab=None):
        doc = self._session_for(tab).require()
        found = forms.listing(doc, None if index is None else int(index))
        for field in found:
            field["rect"] = _shown_geometry(doc[field["page"]], field["rect"])
        return found

    @endpoint
    def form_set(self, index, name, value):
        return self._mutate(forms.set_value, int(index), name, value)

    @endpoint
    def boxes_find(self, index, tab=None):
        """Squares that look like tick boxes but have no form field behind them.

        Only looks; changes nothing. Costs a few milliseconds, so the window
        can ask for it every time it draws a page.
        """
        return _shown_items(self._page(index, tab),
                            tickboxes.find(self._session_for(tab).require(), int(index)),
                            "rect")

    @endpoint
    def boxes_toggle(self, index, rect):
        result = self._mutate(tickboxes.toggle, int(index),
                              _page_geometry(self._page(index), rect))
        if isinstance(result, dict) and result.get("rect"):
            result["rect"] = _shown_geometry(self._page(index), result["rect"])
        return result

    @endpoint
    def form_set_widget(self, index, xref, value):
        """Set one widget by the object it is, rather than by its name.

        What the window uses, because a click lands on a particular button
        and a radio group's buttons all carry the same name.
        """
        return self._mutate(forms.set_widget, int(index), int(xref), value)

    @endpoint
    def form_set_many(self, values):
        return self._mutate(forms.set_many, values or [])

    @endpoint
    def form_add(self, index, kind, rect, name, value="", options=None,
                 size=11, required=False):
        return self._mutate(forms.add_field, int(index), kind,
                            _page_geometry(self._page(index), rect), name, value,
                            options or [], float(size), bool(required))

    @endpoint
    def form_delete(self, index, name):
        return self._mutate(forms.delete_field, int(index), name)

    @endpoint
    def form_export(self):
        target = self._ask_save(self._default_name("_fields.csv"),
                                ("CSV files (*.csv)",))
        if not target:
            return {"cancelled": True}
        return forms.export_csv(self._session.require(), target)

    @endpoint
    def form_import(self):
        chosen = self._ask_open(types=("CSV files (*.csv)",))
        if not chosen:
            return {"cancelled": True}
        return self._mutate(forms.import_csv, chosen[0])

    @endpoint
    def form_flatten(self):
        result = self._mutate(forms.flatten)
        self._session.reload()
        return result

    # ---- security & redaction -------------------------------------------

    @endpoint
    def security_info(self):
        return security.describe(self._session.require(),
                                 self._session.encrypted)

    @endpoint
    def protect(self, user_password="", owner_password="", allowed=None):
        target = self._ask_save(self._default_name("_protected.pdf"))
        if not target:
            return {"cancelled": True}
        return security.save_protected(self._session.require(), target,
                                       user_password, owner_password, allowed)

    @endpoint
    def unprotect(self):
        target = self._ask_save(self._default_name("_unlocked.pdf"))
        if not target:
            return {"cancelled": True}
        return security.save_unprotected(self._session.require(), target)

    @endpoint
    def redact_mark(self, index, rects, label=""):
        return self._mutate(security.mark, int(index),
                            _page_geometry(self._page(index), rects), label)

    @endpoint
    def redact_search(self, needle):
        return self._mutate(security.mark_matches, needle)

    @endpoint
    def redact_pending(self, index):
        return {"count": security.pending(self._session.require(), int(index))}

    @endpoint
    def redact_apply(self, remove_images=True):
        result = self._mutate(security.apply, bool(remove_images))
        self._session.reload()
        return result

    @endpoint
    def redact_clear(self):
        return self._mutate(security.clear_marks)

    # ---- conversion -----------------------------------------------------

    @endpoint
    def export_docx(self):
        target = self._ask_save(self._default_name(".docx"),
                                ("Word documents (*.docx)",))
        if not target:
            return {"cancelled": True}
        return convert.to_docx(self._session.require(), target)

    @endpoint
    def export_xlsx(self):
        target = self._ask_save(self._default_name(".xlsx"),
                                ("Excel workbooks (*.xlsx)",))
        if not target:
            return {"cancelled": True}
        return convert.to_xlsx(self._session.require(), target)

    @endpoint
    def export_pptx(self, mode="editable"):
        target = self._ask_save(self._default_name(".pptx"),
                                ("PowerPoint decks (*.pptx)",))
        if not target:
            return {"cancelled": True}
        return convert.to_pptx(self._session.require(), target, mode)

    @endpoint
    def export_images(self, dpi=200, fmt="png"):
        folder = self._ask_folder()
        if not folder:
            return {"cancelled": True}
        return convert.to_images(self._session.require(), folder, int(dpi), fmt)

    @endpoint
    def export_text(self):
        target = self._ask_save(self._default_name(".txt"),
                                ("Text files (*.txt)",))
        if not target:
            return {"cancelled": True}
        return convert.to_text(self._session.require(), target)

    @endpoint
    def create_from_files(self):
        chosen = self._ask_open(multiple=True, types=ANY_INPUT)
        if not chosen:
            return {"cancelled": True}
        built = convert.from_files(chosen)
        return self._session.adopt(built, path=None)

    @endpoint
    def ocr_status(self):
        return convert.ocr_status()

    @endpoint
    def ocr_run(self, language="eng", dpi=220, force=False):
        result = self._mutate(convert.ocr, language, int(dpi), None, bool(force))
        self._session.reload()
        return result

    @endpoint
    def compress(self, level="medium"):
        target = self._ask_save(self._default_name("_compressed.pdf"))
        if not target:
            return {"cancelled": True}
        before = os.path.getsize(self._session.path) if self._session.path and \
            os.path.isfile(self._session.path) else None
        result = convert.compress(self._session.require(), target, level)
        result["before"] = before
        return result

    # ---- decoration -----------------------------------------------------

    @endpoint
    def watermark(self, text, pages_list=None, size=48, color=None, opacity=0.25,
                  angle=45, behind=False):
        return self._mutate(decorate.watermark_text, text, pages_list, float(size),
                            _color(color, (0.6, 0.6, 0.6)), float(opacity),
                            float(angle), "Helvetica", bool(behind))

    @endpoint
    def watermark_image(self, pages_list=None, scale=0.5, behind=True):
        chosen = self._ask_open(types=IMAGE_TYPES)
        if not chosen:
            return {"cancelled": True}
        return self._mutate(decorate.watermark_image, chosen[0], pages_list,
                            float(scale), bool(behind))

    @endpoint
    def stamp_text(self, template, position="bottom-center", pages_list=None,
                   size=9, color=None, margin=36, start_at=1, skip_first=False):
        return self._mutate(decorate.stamp_text, template, position, pages_list,
                            float(size), _color(color, (0.2, 0.2, 0.2)),
                            "Helvetica", float(margin), int(start_at),
                            bool(skip_first))

    @endpoint
    def stamp(self, kind, fields, pages="", size=9, margin=36, start_at=1,
              skip_first=False):
        """Page numbers or a header and footer: templates by position.

        `pages` is typed the way people read it ("2-10"); empty means all.
        """
        doc = self._session.require()
        chosen = printing.parse_range(pages, doc.page_count)
        if pages and str(pages).strip() and not chosen:
            # An empty choice means every page, which is not what a typo meant.
            raise ValueError("None of those pages are in this document, which has %d."
                             % doc.page_count)
        return self._mutate(decorate.stamp, kind, dict(fields or {}), chosen,
                            float(size), (0.2, 0.2, 0.2), "Helvetica", float(margin),
                            int(start_at), bool(skip_first), None,
                            os.path.basename(self._session.path or ""))

    @endpoint
    def stamp_remove(self, kind):
        return self._mutate(decorate.remove_stamps, kind)

    @endpoint
    def bates(self, prefix="", start=1, digits=6, suffix="", position="bottom-right",
              size=9, all_tabs=False):
        """Bates-number this document, or every open one in tab order.

        Numbering runs on from one document to the next, which is the point
        of Bates numbers: a production set is numbered as one sequence.
        """
        order = range(len(self._docs)) if all_tabs else [self._active]
        number = int(start)
        if number < 0:
            raise ValueError("Bates numbers start from zero or more.")
        done, changed = [], []
        for index in order:
            session = self._docs[index]
            if session.doc is None:
                continue
            recorded = session.checkpoint()
            changed.append((session, recorded))
            try:
                result = decorate.stamp(
                    session.doc, "bates", {position: "{bates}"}, None, float(size),
                    (0, 0, 0), "Helvetica", 36, 1, False,
                    {"prefix": prefix, "start": number, "digits": int(digits),
                     "suffix": suffix},
                    os.path.basename(session.path or ""))
            except Exception as exc:
                # A production set is numbered as one sequence or not at all:
                # every document already numbered in this run goes back too.
                for earlier, mark in changed:
                    earlier.rollback(mark)
                name = session.info().get("name") or "a document"
                raise PdfError("Could not number %s (%s), so no document was numbered."
                               % (name, exc)) from exc
            done.append({"name": session.info().get("name"), "first": result.get("first"),
                         "last": result.get("last"), "pages": result["pages"]})
            number = result.get("next", number)
        for session, _ in changed:
            session.touch()
        if not done:
            raise NoDocument("No document is open.")
        return {"documents": done, "next": number}

    @endpoint
    def background(self, pages_list=None, color=None):
        return self._mutate(decorate.background, pages_list, _maybe_color(color), None)
