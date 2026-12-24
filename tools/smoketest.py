"""
End-to-end check of the GUI against the simulated scanner - still no hardware.

    python tools\\smoketest.py

Drives the real ScannerApp: preview, auto-crop, mouse drag selection and scan,
then verifies the geometry that reached scanimage and the files produced.
A Tk window opens for a moment and closes by itself.
"""

import os
import sys
import tempfile
import time
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

LOG = os.path.join(tempfile.gettempdir(), "smoketest_scanimage.log")
if os.path.exists(LOG):
    os.remove(LOG)
os.environ["SCANNERCANOSCAN_SCANIMAGE"] = os.path.join(ROOT, "tools", "mock_scanimage.py")
os.environ["SCANNERCANOSCAN_MOCK_LOG"] = LOG
# The test changes mode/DPI/format: keep that away from the user's real settings.
SETTINGS = os.path.join(tempfile.gettempdir(), "smoketest_settings.json")
if os.path.exists(SETTINGS):
    os.remove(SETTINGS)
os.environ["SCANNERCANOSCAN_SETTINGS"] = SETTINGS

import scanner_app                                          # noqa: E402
from tools.mock_scanimage import DOC_MM                      # noqa: E402

OUT_DIR = os.path.join(tempfile.gettempdir(), "scannercanoscan_smoketest")
os.makedirs(OUT_DIR, exist_ok=True)
for _f in os.listdir(OUT_DIR):           # leftovers from an interrupted run
    os.remove(os.path.join(OUT_DIR, _f))
scanner_app.SCAN_DIR = OUT_DIR

FAILURES = []


def check(name, cond, detail=""):
    print(("  OK   " if cond else "  FAIL ") + name + (f"  {detail}" if detail else ""))
    if not cond:
        FAILURES.append(name)


def last_call():
    with open(LOG, encoding="utf-8") as fh:
        return fh.read().strip().splitlines()[-1].split()


def geometry_of(argv):
    return {k: float(argv[argv.index(k) + 1]) for k in ("-l", "-t", "-x", "-y")}


def event(x, y):
    return types.SimpleNamespace(x=x, y=y)


def wait_idle(app, timeout=60):
    """Let background work finish (e.g. the scanner check the app starts
    200 ms after launch): actions that respect app.busy would be ignored."""
    end = time.time() + timeout
    while app.busy and time.time() < end:
        app.update()
        time.sleep(0.05)
    app.update()


def main():
    app = scanner_app.ScannerApp()
    # The test calls every job directly on this thread. Background jobs (like the
    # scanner check the app starts 200 ms after launch) need a running mainloop
    # to update the UI, which a test driven by update() does not have.
    app._start_bg = lambda fn, *args: None
    app.geometry("980x640")
    app.update()

    print("detection")
    check("mock scanner is detected", app.check_scanner() is True)

    print("preview")
    app._preview_job()
    app.update()
    check("preview image loaded", app.preview_img is not None,
          str(app.preview_img.size) if app.preview_img else "")
    check("preview is a full-bed scan",
          geometry_of(last_call()) == {"-l": 0.0, "-t": 0.0, "-x": 215.0, "-y": 297.0})
    check("preview runs at 75 DPI", "75" in last_call())
    check("canvas knows where the preview is drawn", app.disp is not None, str(app.disp))

    print("auto-crop")
    app.do_autocrop()
    app.update()
    dl, dt, dw, dh = DOC_MM
    sel = app.sel_mm
    check("a document was detected", sel is not None)
    check("auto-crop matches the simulated document within the 1 mm margin",
          sel and abs(sel[0] - dl) <= 2 and abs(sel[1] - dt) <= 2
          and abs(sel[2] - dw) <= 4 and abs(sel[3] - dh) <= 4,
          " ".join(f"{v:.1f}" for v in sel) if sel else "")
    check("the area label follows the selection", "mm" in app.area_var.get(),
          app.area_var.get())

    print("mouse selection")
    x0, y0, w, h = app.disp
    app._on_press(event(x0 + w // 4, y0 + h // 4))
    app._on_drag(event(x0 + w // 2, y0 + h // 2))
    app._on_release(event(x0 + w // 2, y0 + h // 2))
    app.update()
    sel = app.sel_mm
    check("dragging a quarter of the bed selects a quarter of the bed",
          sel and abs(sel[2] - scanner_app.BED_W_MM / 4) < 2
          and abs(sel[3] - scanner_app.BED_H_MM / 4) < 2,
          " ".join(f"{v:.1f}" for v in sel) if sel else "")

    print("scan with the selection")
    app.fmt_var.set("PNG")
    app.dpi_var.set("150")
    app._scan_job()
    app.update()
    geo = geometry_of(last_call())
    check("the selection reached scanimage unchanged",
          abs(geo["-l"] - sel[0]) < 0.1 and abs(geo["-t"] - sel[1]) < 0.1
          and abs(geo["-x"] - sel[2]) < 0.1 and abs(geo["-y"] - sel[3]) < 0.1, str(geo))
    files = sorted(os.listdir(OUT_DIR))
    check("a file was written", len(files) == 1, ", ".join(files))
    if files:
        from PIL import Image
        # Close the file: an open handle stops Windows from deleting it later.
        with Image.open(os.path.join(OUT_DIR, files[0])) as img:
            size = img.size
        expect = (round(sel[2] * 150 / 25.4), round(sel[3] * 150 / 25.4))
        check("the file has the pixel size implied by area x DPI",
              size == expect, f"{size} vs {expect}")

    print("reset")
    app.clear_selection()
    app.update()
    check("reset goes back to the full bed", app.sel_mm is None)
    app._scan_job()
    app.update()
    check("a scan after reset covers the whole bed",
          geometry_of(last_call()) == {"-l": 0.0, "-t": 0.0, "-x": 215.0, "-y": 297.0})

    print("other formats")
    for fmt, ext in (("JPEG", ".jpg"), ("PDF", ".pdf"), ("TIFF", ".tif")):
        app.fmt_var.set(fmt)
        app._scan_job()
        app.update()
        check(f"{fmt} output written",
              any(f.endswith(ext) for f in os.listdir(OUT_DIR)))
        if fmt == "PDF":
            check("PDF is converted locally: scanimage is asked for PNG",
                  "--format=png" in last_call(), " ".join(last_call()))

    print("multi-page PDF")
    from PIL import PdfParser
    before = set(os.listdir(OUT_DIR))
    app.dpi_var.set("75")
    for _ in range(3):
        app._add_page_job()
        app.update()
    check("three pages collected", len(app.pages) == 3, str(len(app.pages)))
    check("Save PDF is enabled", str(app.btn_save_pdf.cget("state")) == "normal")
    wait_idle(app)
    app.do_remove_page()
    app.update()
    check("remove last page leaves two", len(app.pages) == 2)
    pages_dir = app.pages_dir
    app._save_pdf_job()
    app.update()
    pdfs = [f for f in set(os.listdir(OUT_DIR)) - before if f.endswith(".pdf")]
    check("one PDF written", len(pdfs) == 1, ", ".join(pdfs))
    if pdfs:
        with PdfParser.PdfParser(os.path.join(OUT_DIR, pdfs[0])) as pdf:
            n = len(pdf.pages)
        check("the PDF has two pages", n == 2, str(n))
    check("pages cleared after saving", app.pages == [] and not os.path.exists(pages_dir))
    check("Save PDF is disabled again", str(app.btn_save_pdf.cget("state")) == "disabled")

    print("settings panel scrolling")
    app.geometry("980x420")
    app.update()
    first, last = app.side_canvas.yview()
    check("a short window makes the settings panel scrollable", last < 1.0, f"{first}-{last}")
    app.side_canvas.yview_moveto(1.0)
    app.update()
    check("it scrolls to the bottom", app.side_canvas.yview()[1] >= 0.999)
    app.geometry("980x1000")
    app.update()
    check("a tall window needs no scrolling", app.side_canvas.yview() == (0.0, 1.0),
          str(app.side_canvas.yview()))
    app.geometry("980x640")
    app.update()

    print("cancel")
    check("the mock is force-stopped (kill.exe is only for the real scanimage)",
          scanner_app.interrupt_scanimage(types.SimpleNamespace(pid=1)) is False)
    wait_idle(app)
    target = os.path.join(OUT_DIR, "cancelled.png")
    app._cancel = True          # as if Cancel was pressed as the scan started
    try:
        app._scan_to_file(75, "Color", "png", target)
        check("a cancelled scan raises ScanCancelled", False)
    except scanner_app.ScanCancelled:
        check("a cancelled scan raises ScanCancelled", True)
    app.update()
    check("no file is left by a cancelled scan", not os.path.exists(target))
    check("the scanimage process is gone", app.proc is None)
    check("Cancel is disabled again", str(app.btn_cancel.cget("state")) == "disabled")
    before_pages = len(app.pages)
    try:
        app._add_page_job()
    except scanner_app.ScanCancelled:
        pass
    check("a cancelled page is not added to the PDF", len(app.pages) == before_pages)
    app._cancel = False

    print("remembered settings")
    app.mode_var.set("Grayscale")
    app.dpi_var.set("600")
    app.fmt_var.set("JPEG")
    saved = scanner_app.load_settings()
    check("a changed choice is saved straight away",
          saved == {"mode": "Grayscale", "dpi": "600", "format": "JPEG"}, str(saved))

    print("version")
    check("version is in the window title", scanner_app.APP_VERSION in app.title(),
          app.title())

    app.destroy()

    restarted = scanner_app.ScannerApp()
    restarted._start_bg = lambda fn, *args: None
    restarted.update()
    got = (restarted.mode_var.get(), restarted.dpi_var.get(), restarted.fmt_var.get())
    check("a restarted app comes back with the saved choices",
          got == ("Grayscale", "600", "JPEG"), str(got))
    restarted.destroy()


if __name__ == "__main__":
    main()
    print()
    for f in os.listdir(OUT_DIR):
        os.remove(os.path.join(OUT_DIR, f))
    if FAILURES:
        print(f"{len(FAILURES)} FAILED: " + ", ".join(FAILURES))
        sys.exit(1)
    print("all checks passed")
