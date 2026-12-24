"""
ScannerCanoScan - Free scanning software for LM983x-based USB scanners
(Canon CanoScan N670U and other models supported by the SANE "plustek" backend).

100% native Windows: SANE (plustek backend) compiled for Windows (Cygwin port),
scanner accessed through the WinUSB driver (installed once with Zadig).
No external runtime dependencies: everything is bundled inside the executable.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import tkinter as tk
from datetime import datetime
from tkinter import messagebox, ttk

from PIL import Image, ImageChops, ImageTk

APP_NAME = "ScannerCanoScan"
APP_VERSION = "1.1.0"

if getattr(sys, "frozen", False):
    BUNDLE_DIR = sys._MEIPASS            # resources extracted by PyInstaller
    APP_DIR = os.path.dirname(sys.executable)
else:
    BUNDLE_DIR = os.path.dirname(os.path.abspath(__file__))
    APP_DIR = BUNDLE_DIR

SANE_BIN = os.path.join(BUNDLE_DIR, "sane-win64", "bin")
SCANIMAGE = os.path.join(SANE_BIN, "scanimage.exe")
# Cygwin's kill.exe (same Cygwin as scanimage): sends scanimage a real SIGINT,
# so it calls sane_cancel and leaves the scanner in a clean state. Optional:
# without it, Cancel can only force-stop scanimage.
KILL_EXE = os.path.join(SANE_BIN, "kill.exe")
SCAN_DIR = os.path.join(APP_DIR, "Scans")

MODES = {"Color": "Color", "Grayscale": "Gray", "Black & white": "Lineart"}
DPI_VALUES = ["75", "150", "300", "600"]
FORMATS = ["PNG", "JPEG", "PDF", "TIFF"]

# Mode / DPI / format are remembered between runs. Stored per user, not next to
# the exe (which may sit in a read-only folder such as Program Files).
# SCANNERCANOSCAN_SETTINGS overrides the path (the tests use a temp file).
SETTINGS_FILE = os.environ.get("SCANNERCANOSCAN_SETTINGS") or os.path.join(
    os.environ.get("APPDATA") or os.path.expanduser("~"), APP_NAME, "settings.json")
DEFAULT_SETTINGS = {"mode": "Color", "dpi": "300", "format": "PNG"}
SETTING_CHOICES = {"mode": list(MODES), "dpi": DPI_VALUES, "format": FORMATS}


def load_settings(path=None):
    """Saved settings, falling back to the defaults for anything missing,
    unreadable or no longer offered (e.g. a DPI removed in a later version)."""
    settings = dict(DEFAULT_SETTINGS)
    try:
        with open(path or SETTINGS_FILE, encoding="utf-8") as fh:
            saved = json.load(fh)
    except (OSError, ValueError):
        return settings
    if isinstance(saved, dict):
        for key, choices in SETTING_CHOICES.items():
            if str(saved.get(key)) in choices:
                settings[key] = str(saved[key])
    return settings


def save_settings(settings, path=None):
    """Best effort: failing to remember settings must never break a scan."""
    path = path or SETTINGS_FILE
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(settings, fh, indent=2)
        os.replace(tmp, path)
    except OSError:
        pass

# Full flatbed area in mm (the backend default is only 103x76mm).
BED_W_MM = 215.0
BED_H_MM = 297.0
# Anything smaller than this is treated as a stray click, not a selection.
MIN_SEL_MM = 5.0

CREATE_NO_WINDOW = 0x08000000


def to_cygpath(path):
    """C:\\dir\\file -> /cygdrive/c/dir/file (scanimage is a Cygwin binary)."""
    drive, rest = os.path.splitdrive(path)
    return "/cygdrive/" + drive[0].lower() + rest.replace("\\", "/")


def scanimage_cmd():
    """The scanimage command line. SCANNERCANOSCAN_SCANIMAGE overrides it
    (used by tools/mock_scanimage.py to develop without the hardware)."""
    override = os.environ.get("SCANNERCANOSCAN_SCANIMAGE")
    if not override:
        return [SCANIMAGE]
    if override.lower().endswith(".py"):
        if getattr(sys, "frozen", False):
            # sys.executable is this app, not a Python interpreter.
            raise RuntimeError(
                "SCANNERCANOSCAN_SCANIMAGE must point to an .exe in the packaged build; "
                "the .py mock only works when running from source."
            )
        return [sys.executable, override]
    return [override]


class ScanCancelled(Exception):
    """The user pressed Cancel while scanimage was running."""


def interrupt_scanimage(proc):
    """Send scanimage SIGINT, like Ctrl+C in a terminal. On the first one it
    calls sane_cancel (the scanner stops and parks its head) and exits; on a
    second one it exits at once. Returns False if it could not be sent.

    Killing scanimage with TerminateProcess instead leaves the scanner in the
    middle of a USB transfer, and it is then not detected again until it is
    unplugged. A console Ctrl+C does not work: Cygwin ignores it for a process
    whose output is redirected. Cygwin's own kill.exe -W does work."""
    if not os.path.exists(KILL_EXE) or os.environ.get("SCANNERCANOSCAN_SCANIMAGE"):
        return False
    try:
        r = subprocess.run([KILL_EXE, "-INT", "-W", str(proc.pid)], capture_output=True,
                           timeout=10, cwd=SANE_BIN, creationflags=CREATE_NO_WINDOW)
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def stop_scanimage(proc, grace=30):
    """Stop a running scanimage as cleanly as possible (blocks; run it in a thread)."""
    def wait(seconds):
        try:
            proc.wait(timeout=seconds)
            return True
        except subprocess.TimeoutExpired:
            return False

    if proc.poll() is not None:
        return
    if interrupt_scanimage(proc) and wait(grace):
        return                           # clean stop: sane_cancel ran
    if interrupt_scanimage(proc) and wait(5):
        return                           # second signal: immediate exit
    proc.terminate()                     # last resort


def run_scanimage(args, timeout=900, on_start=None):
    """Run scanimage and wait for it. on_start(proc) receives the running
    process as soon as it exists, so the caller can terminate it (Cancel)."""
    cwd = SANE_BIN if os.path.isdir(SANE_BIN) else APP_DIR
    p = subprocess.Popen(
        scanimage_cmd() + args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        cwd=cwd, creationflags=CREATE_NO_WINDOW,
    )
    if on_start:
        on_start(p)
    try:
        out, err = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        p.kill()
        p.communicate()
        raise
    return p.returncode, out, err


# ---------------- Geometry (pure functions, unit-testable without Tk) ----------------

def clamp(v, lo, hi):
    return lo if v < lo else hi if v > hi else v


def area_args(sel_mm=None):
    """SANE geometry: -l/-t = top-left corner, -x/-y = width/height, in mm."""
    left, top, width, height = sel_mm if sel_mm else (0.0, 0.0, BED_W_MM, BED_H_MM)
    return ["-l", f"{left:.1f}", "-t", f"{top:.1f}",
            "-x", f"{width:.1f}", "-y", f"{height:.1f}"]


def canvas_to_mm(cx, cy, disp):
    """Canvas pixel -> flatbed mm. disp = (x0, y0, w, h) of the preview on canvas."""
    x0, y0, w, h = disp
    fx = clamp((cx - x0) / w, 0.0, 1.0)
    fy = clamp((cy - y0) / h, 0.0, 1.0)
    return fx * BED_W_MM, fy * BED_H_MM


def mm_to_canvas(mx, my, disp):
    x0, y0, w, h = disp
    return x0 + (mx / BED_W_MM) * w, y0 + (my / BED_H_MM) * h


def rect_to_sel_mm(p0, p1, disp):
    """Two canvas points -> (left, top, width, height) in mm, None if too small."""
    ax, ay = canvas_to_mm(p0[0], p0[1], disp)
    bx, by = canvas_to_mm(p1[0], p1[1], disp)
    left, top = min(ax, bx), min(ay, by)
    width, height = abs(bx - ax), abs(by - ay)
    if width < MIN_SEL_MM or height < MIN_SEL_MM:
        return None
    return left, top, width, height


def _border_level(gray, band=4):
    """Median grey level of the image border = the empty flatbed background."""
    w, h = gray.size
    band = max(1, min(band, w, h))
    px = []
    px += list(gray.crop((0, 0, w, band)).getdata())
    px += list(gray.crop((0, h - band, w, h)).getdata())
    px += list(gray.crop((0, 0, band, h)).getdata())
    px += list(gray.crop((w - band, 0, w, h)).getdata())
    px.sort()
    return px[len(px) // 2]


def autocrop_sel_mm(img, tolerance=18, margin_mm=1.0):
    """Bounding box of the document on a full-bed preview -> (l, t, w, h) in mm.

    The background level is measured on the image border, so it works both with
    the lid closed (white) and open (dark)."""
    gray = img.convert("L")
    bg = _border_level(gray)
    diff = ImageChops.difference(gray, Image.new("L", gray.size, bg))
    box = diff.point(lambda p: 255 if p > tolerance else 0).getbbox()
    if not box:
        return None
    iw, ih = gray.size
    left = clamp(box[0] / iw * BED_W_MM - margin_mm, 0.0, BED_W_MM)
    top = clamp(box[1] / ih * BED_H_MM - margin_mm, 0.0, BED_H_MM)
    right = clamp(box[2] / iw * BED_W_MM + margin_mm, 0.0, BED_W_MM)
    bottom = clamp(box[3] / ih * BED_H_MM + margin_mm, 0.0, BED_H_MM)
    if right - left < MIN_SEL_MM or bottom - top < MIN_SEL_MM:
        return None
    return left, top, right - left, bottom - top


def pdf_ready(img):
    """Convert an image to a mode the PDF writer accepts (1, L, RGB, CMYK)."""
    if img.mode in ("1", "L", "RGB", "CMYK"):
        return img
    if img.mode in ("I;16", "I;16B", "I;16L", "I"):
        # 16-bit grey: scale down to 8 bits.
        return img.point(lambda p: p / 256).convert("L")
    if img.mode in ("LA", "La"):
        return img.convert("L")
    return img.convert("RGB")


def write_pdf(pages, out_path):
    """Write scanned pages into one PDF.

    pages: list of (image_path, dpi). Each page keeps its own DPI, so the PDF
    page has the real physical size of the scanned area. Pages are written one
    at a time (append mode), so even many 600 DPI pages need little memory.
    The bundled scanimage cannot produce PDF itself, hence the conversion."""
    if not pages:
        raise ValueError("No pages to write.")
    tmp = out_path + ".part"
    try:
        for i, (path, dpi) in enumerate(pages):
            with Image.open(path) as img:
                pdf_ready(img).save(tmp, "PDF", resolution=float(dpi), append=i > 0)
        os.replace(tmp, out_path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def describe_sel(sel_mm):
    if not sel_mm:
        return f"Scan area: full bed ({BED_W_MM:.0f} x {BED_H_MM:.0f} mm)"
    left, top, width, height = sel_mm
    return (f"Scan area: {width:.0f} x {height:.0f} mm "
            f"(offset {left:.0f}, {top:.0f} mm)")


class ScannerApp(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(f"{APP_NAME} {APP_VERSION} — SANE LM983x scanner")
        self.geometry("980x720")
        self.minsize(760, 420)       # the settings panel scrolls when it doesn't fit
        self.busy = False
        self.proc = None             # running scanimage process, for Cancel
        self._cancel = False         # Cancel pressed during the current job
        self.preview_img = None      # PIL image of the last full-bed preview
        self.tk_img = None           # keep a reference or Tk garbage-collects it
        self.disp = None             # (x0, y0, w, h) of the preview on the canvas
        self.sel_mm = None           # selected area in mm, None = full bed
        self._drag_from = None
        self.pages = []              # multi-page PDF in progress: [(png_path, dpi)]
        self.pages_dir = None        # temp folder holding those pages
        self._build_ui()
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(200, lambda: self._start_bg(self.check_scanner))

    # ---------------- UI ----------------
    def _build_scroll_panel(self):
        """Settings panel that gets a vertical scroll bar when the window is too
        short to show every button. Returns the frame to put the widgets in."""
        side = ttk.Frame(self)
        side.pack(side="left", fill="y")
        bg = ttk.Style().lookup("TFrame", "background") or self.cget("bg")
        canvas = tk.Canvas(side, highlightthickness=0, borderwidth=0, background=bg)
        bar = ttk.Scrollbar(side, orient="vertical", command=canvas.yview)
        canvas.pack(side="left", fill="y")
        inner = ttk.Frame(canvas, padding=12)
        canvas.create_window((0, 0), window=inner, anchor="nw")

        def on_scroll(first, last):
            # Show the bar only when something is out of view.
            if float(first) <= 0.0 and float(last) >= 1.0:
                bar.pack_forget()
            elif not bar.winfo_ismapped():
                bar.pack(side="left", fill="y", after=canvas)
            bar.set(first, last)
        canvas.configure(yscrollcommand=on_scroll)

        def on_resize(_event=None):
            canvas.configure(scrollregion=canvas.bbox("all"), width=inner.winfo_reqwidth())
        inner.bind("<Configure>", on_resize)

        def on_wheel(event):
            # Only when the pointer is over the panel (not the preview, not a popup).
            try:
                over = self.winfo_containing(event.x_root, event.y_root)
            except KeyError:                       # Tk-internal widget, e.g. a drop-down list
                return None
            path, root = str(over), str(side)
            if over is None or not (path == root or path.startswith(root + ".")) \
                    or ".popdown" in path:         # an open drop-down list scrolls itself
                return None
            if canvas.yview() != (0.0, 1.0):
                canvas.yview_scroll(int(-event.delta / 120), "units")
            return "break"
        self.bind_all("<MouseWheel>", on_wheel)
        # Over a drop-down the wheel would silently change mode/DPI/format:
        # scroll the panel instead.
        self.bind_class("TCombobox", "<MouseWheel>", on_wheel)
        self.side_canvas = canvas
        self.side_frame = side
        return inner

    def _build_ui(self):
        left = self._build_scroll_panel()

        ttk.Label(left, text="Settings", font=("Segoe UI", 12, "bold")).pack(
            anchor="w", pady=(0, 8)
        )

        saved = load_settings()

        ttk.Label(left, text="Mode").pack(anchor="w")
        self.mode_var = tk.StringVar(value=saved["mode"])
        ttk.Combobox(
            left, textvariable=self.mode_var, values=list(MODES), state="readonly", width=18
        ).pack(anchor="w", pady=(0, 8))

        ttk.Label(left, text="Resolution (DPI)").pack(anchor="w")
        self.dpi_var = tk.StringVar(value=saved["dpi"])
        ttk.Combobox(
            left, textvariable=self.dpi_var, values=DPI_VALUES, state="readonly", width=18
        ).pack(anchor="w", pady=(0, 8))

        ttk.Label(left, text="File format").pack(anchor="w")
        self.fmt_var = tk.StringVar(value=saved["format"])
        ttk.Combobox(
            left, textvariable=self.fmt_var, values=FORMATS, state="readonly", width=18
        ).pack(anchor="w", pady=(0, 16))

        # Save as soon as a choice changes, so it survives even a crash.
        for var in (self.mode_var, self.dpi_var, self.fmt_var):
            var.trace_add("write", lambda *_: self._save_settings())

        self.btn_preview = ttk.Button(left, text="Preview (75 DPI)", command=self.do_preview)
        self.btn_preview.pack(fill="x", pady=2)
        self.btn_scan = ttk.Button(left, text="SCAN", command=self.do_scan)
        self.btn_scan.pack(fill="x", pady=2)
        self.btn_cancel = ttk.Button(left, text="Cancel scan", command=self.do_cancel,
                                     state="disabled")
        self.btn_cancel.pack(fill="x", pady=2)

        ttk.Separator(left).pack(fill="x", pady=(14, 8))
        ttk.Label(left, text="Scan area", font=("Segoe UI", 10, "bold")).pack(anchor="w")
        self.area_var = tk.StringVar(value=describe_sel(None))
        ttk.Label(left, textvariable=self.area_var, wraplength=170,
                  foreground="#333333").pack(anchor="w", pady=(2, 6))
        ttk.Label(left, text="Drag on the preview to select an area.",
                  wraplength=170, foreground="#777777").pack(anchor="w", pady=(0, 6))
        self.btn_autocrop = ttk.Button(left, text="Auto-crop", command=self.do_autocrop)
        self.btn_autocrop.pack(fill="x", pady=2)
        ttk.Button(left, text="Reset to full area", command=self.clear_selection).pack(
            fill="x", pady=2
        )

        ttk.Separator(left).pack(fill="x", pady=(14, 8))
        ttk.Label(left, text="Multi-page PDF", font=("Segoe UI", 10, "bold")).pack(anchor="w")
        self.pages_var = tk.StringVar(value="No pages yet.")
        ttk.Label(left, textvariable=self.pages_var, wraplength=170,
                  foreground="#333333").pack(anchor="w", pady=(2, 6))
        ttk.Button(left, text="Scan page + add to PDF", command=self.do_add_page).pack(
            fill="x", pady=2
        )
        self.btn_remove_page = ttk.Button(left, text="Remove last page",
                                          command=self.do_remove_page, state="disabled")
        self.btn_remove_page.pack(fill="x", pady=2)
        self.btn_save_pdf = ttk.Button(left, text="Save PDF", command=self.do_save_pdf,
                                       state="disabled")
        self.btn_save_pdf.pack(fill="x", pady=2)
        self.btn_discard = ttk.Button(left, text="Discard pages", command=self.do_discard_pages,
                                      state="disabled")
        self.btn_discard.pack(fill="x", pady=2)

        ttk.Separator(left).pack(fill="x", pady=(14, 8))
        ttk.Button(left, text="Open Scans folder", command=self.open_folder).pack(
            fill="x", pady=2
        )
        ttk.Button(left, text="Check scanner", command=lambda: self._start_bg(self.check_scanner)).pack(
            fill="x", pady=2
        )
        ttk.Label(left, text=f"v{APP_VERSION}", foreground="#999999").pack(
            anchor="w", pady=(16, 0)
        )

        right = ttk.Frame(self, padding=8)
        right.pack(side="left", fill="both", expand=True)
        self.canvas = tk.Canvas(right, bg="#2b2b2b", highlightthickness=0, cursor="cross")
        self.canvas.pack(fill="both", expand=True)
        self.canvas.bind("<ButtonPress-1>", self._on_press)
        self.canvas.bind("<B1-Motion>", self._on_drag)
        self.canvas.bind("<ButtonRelease-1>", self._on_release)
        self.canvas.bind("<Configure>", lambda e: self._render())

        self.status_var = tk.StringVar(value="Starting…")
        bar = ttk.Frame(self)
        # Its own row at the bottom (packed before the panel), not drawn over it.
        bar.pack(side="bottom", fill="x", before=self.side_frame)
        self.progress = ttk.Progressbar(bar, mode="indeterminate", length=160)
        ttk.Label(bar, textvariable=self.status_var, padding=(8, 4)).pack(side="left")
        self.progress.pack(side="right", padx=8, pady=4)

    def set_status(self, text, spinning=False):
        def _apply():
            self.status_var.set(text)
            if spinning:
                self.progress.start(12)
            else:
                self.progress.stop()
        self.after(0, _apply)

    def _start_bg(self, fn, *args):
        if self.busy:
            return
        self.busy = True
        self._cancel = False
        threading.Thread(target=self._bg_wrapper, args=(fn,) + args, daemon=True).start()

    def _bg_wrapper(self, fn, *args):
        try:
            fn(*args)
        except ScanCancelled:
            self.set_status("Scan cancelled.")
        except Exception as e:
            self.set_status(f"Error: {e}")
            self.after(0, lambda: messagebox.showerror("Error", str(e)))
        finally:
            self.busy = False

    # ---------------- Scanner ----------------
    def check_scanner(self):
        self.set_status("Detecting scanner…", spinning=True)
        rc, out, err = run_scanimage(["-L"], timeout=120)
        txt = (out + err).decode(errors="replace")
        if "plustek" in txt:
            self.set_status("Scanner ready ✔")
            return True
        self.set_status(
            "Scanner not detected: check the USB cable and the WinUSB driver (see README)."
        )
        return False

    def _scan_to_file(self, dpi, mode, fmt, win_path, sel_mm=None, timeout=900):
        args = ["--mode", mode, "--resolution", str(dpi)] + area_args(sel_mm) + [
            f"--format={fmt}", "-o", to_cygpath(win_path)
        ]
        self.after(0, lambda: self.btn_cancel.configure(state="normal"))
        try:
            rc, out, err = run_scanimage(args, timeout=timeout, on_start=self._register_proc)
        finally:
            self.proc = None
            self.after(0, lambda: self.btn_cancel.configure(state="disabled"))
        if self._cancel:
            if os.path.exists(win_path):
                os.remove(win_path)      # half-written output
            raise ScanCancelled()
        ok = rc == 0 and os.path.exists(win_path) and os.path.getsize(win_path) > 0
        if not ok:
            output = (out + err).decode(errors="replace")
            hint = ""
            if "no SANE devices found" in output:
                hint = ("\n\nThe scanner is not responding. Unplug its USB cable (or "
                        "switch it off), plug it back in, wait a few seconds and "
                        "try again.")
            raise RuntimeError(f"Scan failed:\n{output.strip()[:800]}{hint}")

    def _register_proc(self, proc):
        self.proc = proc
        if self._cancel:                 # Cancel was pressed before it started
            self._stop_proc(proc)

    def _stop_proc(self, proc, daemon=True):
        # stop_scanimage can wait up to ~35 s for the scanner: never on the UI thread.
        threading.Thread(target=stop_scanimage, args=(proc,), daemon=daemon).start()

    def do_cancel(self):
        if not self.busy or self._cancel:
            return
        self._cancel = True
        self.btn_cancel.configure(state="disabled")
        self.set_status("Cancelling scan… waiting for the scanner to stop", spinning=True)
        proc = self.proc
        if proc is not None and proc.poll() is None:
            self._stop_proc(proc)

    # ---------------- Actions ----------------
    def do_preview(self):
        self._start_bg(self._preview_job)

    def _preview_job(self):
        # The preview is always the full bed: that is what you select an area on.
        self.set_status("Preview in progress…", spinning=True)
        tmp = os.path.join(os.environ.get("TEMP", APP_DIR), "canoscan_preview.png")
        self._scan_to_file(75, "Color", "png", tmp)
        img = Image.open(tmp)
        img.load()
        self.set_status("Preview done ✔ — drag on the image to select an area")
        self.after(0, lambda: self._set_preview(img))

    def do_scan(self):
        self._start_bg(self._scan_job)

    def _scan_job(self):
        dpi = self.dpi_var.get()
        mode = MODES[self.mode_var.get()]
        fmt = self.fmt_var.get().lower()
        sel = self.sel_mm
        ext = {"png": "png", "jpeg": "jpg", "pdf": "pdf", "tiff": "tif"}[fmt]
        os.makedirs(SCAN_DIR, exist_ok=True)
        name = datetime.now().strftime("scan_%Y-%m-%d_%H-%M-%S") + "." + ext
        path = os.path.join(SCAN_DIR, name)

        area = "full bed" if not sel else f"{sel[2]:.0f}x{sel[3]:.0f} mm"
        self.set_status(f"Scanning {area} at {dpi} DPI… (may take minutes)", spinning=True)
        if fmt == "pdf":
            # The bundled scanimage has no PDF writer: scan to PNG, convert here.
            tmp = os.path.join(tempfile.gettempdir(), "canoscan_scan.png")
            if os.path.exists(tmp):
                os.remove(tmp)    # never mistake a previous scan for this one
            self._scan_to_file(dpi, mode, "png", tmp, sel_mm=sel)
            write_pdf([(tmp, dpi)], path)
            self.after(0, lambda: self._show_result(tmp))
            self.set_status(f"Saved: {name} ✔")
            return
        self._scan_to_file(dpi, mode, fmt, path, sel_mm=sel)
        self.set_status(f"Saved: {name} ✔")

        if fmt == "png":
            self.after(0, lambda: self._show_result(path))
        else:
            self.after(0, self.canvas.delete, "all")
            self.after(0, lambda: self.canvas.create_text(
                20, 20, anchor="nw", fill="#dddddd", font=("Segoe UI", 11),
                text=f"File saved:\n{path}\n\n(on-screen preview available for PNG only)"
            ))

    # ---------------- Multi-page PDF ----------------
    def do_add_page(self):
        self._start_bg(self._add_page_job)

    def _add_page_job(self):
        dpi = self.dpi_var.get()
        mode = MODES[self.mode_var.get()]
        sel = self.sel_mm
        if self.pages_dir is None:
            self.pages_dir = tempfile.mkdtemp(prefix="canoscan_pages_")
        n = len(self.pages) + 1
        path = os.path.join(self.pages_dir, f"page_{n:03d}.png")
        self.set_status(f"Scanning page {n} at {dpi} DPI… (may take minutes)", spinning=True)
        self._scan_to_file(dpi, mode, "png", path, sel_mm=sel)
        self.pages.append((path, dpi))
        self.set_status(f"Page {n} added ✔ — place the next page and scan again, "
                        f"or click Save PDF.")
        self.after(0, self._update_pages_ui)
        self.after(0, lambda: self._show_result(path))

    def do_remove_page(self):
        if not self.pages:
            return
        if self.busy:
            self.set_status("Busy — wait for the current operation to finish, then try again.")
            return
        path, _ = self.pages.pop()
        if os.path.exists(path):
            os.remove(path)
        self._update_pages_ui()
        self.set_status(f"Last page removed — {len(self.pages)} page(s) left.")

    def do_save_pdf(self):
        if not self.pages:
            return
        self._start_bg(self._save_pdf_job)

    def _save_pdf_job(self):
        os.makedirs(SCAN_DIR, exist_ok=True)
        name = datetime.now().strftime("scan_%Y-%m-%d_%H-%M-%S") + ".pdf"
        path = os.path.join(SCAN_DIR, name)
        count = len(self.pages)
        self.set_status(f"Writing {count}-page PDF…", spinning=True)
        write_pdf(self.pages, path)
        self._clear_pages()
        self.set_status(f"Saved: {name} ({count} pages) ✔")
        self.after(0, self._update_pages_ui)

    def do_discard_pages(self):
        if not self.pages:
            return
        if self.busy:
            self.set_status("Busy — wait for the current operation to finish, then try again.")
            return
        if not messagebox.askyesno(
                "Discard pages", f"Discard the {len(self.pages)} scanned page(s)?"):
            return
        self._clear_pages()
        self._update_pages_ui()
        self.set_status("Pages discarded.")

    def _clear_pages(self):
        self.pages = []
        if self.pages_dir:
            shutil.rmtree(self.pages_dir, ignore_errors=True)
            self.pages_dir = None

    def _update_pages_ui(self):
        n = len(self.pages)
        self.pages_var.set(f"{n} page(s) ready to save." if n else "No pages yet.")
        state = "normal" if n else "disabled"
        for btn in (self.btn_remove_page, self.btn_save_pdf, self.btn_discard):
            btn.configure(state=state)
        self.btn_save_pdf.configure(text=f"Save PDF ({n} pages)" if n else "Save PDF")

    def _save_settings(self):
        save_settings({"mode": self.mode_var.get(), "dpi": self.dpi_var.get(),
                       "format": self.fmt_var.get()})

    def _on_close(self):
        if self.pages and not messagebox.askyesno(
                "Unsaved pages",
                f"{len(self.pages)} scanned page(s) have not been saved as a PDF.\n"
                "Quit anyway?"):
            return
        self._cancel = True
        if self.proc is not None and self.proc.poll() is None:
            # Don't leave scanimage running. Not a daemon thread: the process
            # stays alive (windowless) until the scanner has stopped cleanly.
            self._stop_proc(self.proc, daemon=False)
        self._clear_pages()
        self.destroy()

    def do_autocrop(self):
        if self.preview_img is None:
            self.set_status("Run a preview first, then Auto-crop.")
            return
        sel = autocrop_sel_mm(self.preview_img)
        if not sel:
            self.set_status("Auto-crop: no document detected — keeping the full area.")
            return
        self._set_selection(sel)
        self.set_status(f"Auto-crop: {sel[2]:.0f} x {sel[3]:.0f} mm ✔")

    def clear_selection(self):
        self._set_selection(None)
        self.set_status("Scan area reset to the full bed.")

    # ---------------- Preview rendering & selection ----------------
    def _set_preview(self, pil_img):
        # A scanned result is not a full-bed image, so it must not be selectable.
        self.preview_img = pil_img
        self._render()

    def _show_result(self, path):
        """Display a finished scan. Not usable as a selection surface."""
        try:
            img = Image.open(path)
            img.load()
        except OSError:
            return
        if self.sel_mm is None:
            self.preview_img = img
        self.tk_img = None
        self._render(override=img)

    def _set_selection(self, sel_mm):
        self.sel_mm = sel_mm
        self.area_var.set(describe_sel(sel_mm))
        self._render()

    def _render(self, override=None):
        self.canvas.delete("all")
        img = override if override is not None else self.preview_img
        if img is None:
            self.disp = None
            self.canvas.create_text(
                20, 20, anchor="nw", fill="#dddddd", font=("Segoe UI", 11),
                text="No preview yet.\n\nClick \"Preview (75 DPI)\" to scan the whole bed,\n"
                     "then drag on the image to select the area to scan."
            )
            return

        cw = max(self.canvas.winfo_width(), 1)
        ch = max(self.canvas.winfo_height(), 1)
        iw, ih = img.size
        scale = min(cw / iw, ch / ih)
        dw, dh = max(1, int(iw * scale)), max(1, int(ih * scale))
        x0, y0 = (cw - dw) // 2, (ch - dh) // 2
        self.tk_img = ImageTk.PhotoImage(img.resize((dw, dh), Image.LANCZOS))
        self.canvas.create_image(x0, y0, anchor="nw", image=self.tk_img)

        if override is None:
            self.disp = (x0, y0, dw, dh)
            self._draw_selection()
        else:
            self.disp = None

    def _draw_selection(self):
        if not self.sel_mm or not self.disp:
            return
        left, top, width, height = self.sel_mm
        x0, y0 = mm_to_canvas(left, top, self.disp)
        x1, y1 = mm_to_canvas(left + width, top + height, self.disp)
        dx, dy, dw, dh = self.disp
        # Dim everything outside the selection.
        for box in ((dx, dy, dx + dw, y0), (dx, y1, dx + dw, dy + dh),
                    (dx, y0, x0, y1), (x1, y0, dx + dw, y1)):
            self.canvas.create_rectangle(*box, fill="#000000", outline="",
                                         stipple="gray50", tags="sel")
        self.canvas.create_rectangle(x0, y0, x1, y1, outline="#00c853", width=2, tags="sel")

    def _on_press(self, event):
        if not self.disp:
            return
        self._drag_from = (event.x, event.y)

    def _on_drag(self, event):
        if not self._drag_from:
            return
        self.canvas.delete("rubber")
        self.canvas.create_rectangle(
            self._drag_from[0], self._drag_from[1], event.x, event.y,
            outline="#00c853", width=2, dash=(4, 3), tags="rubber",
        )

    def _on_release(self, event):
        if not self._drag_from:
            return
        start, self._drag_from = self._drag_from, None
        self.canvas.delete("rubber")
        sel = rect_to_sel_mm(start, (event.x, event.y), self.disp)
        if sel is None:
            # A click (or a selection under 5 mm) means "back to the full bed".
            self._set_selection(None)
            self.set_status("Scan area reset to the full bed.")
            return
        self._set_selection(sel)
        self.set_status(f"Selected area: {sel[2]:.0f} x {sel[3]:.0f} mm ✔")

    def open_folder(self):
        os.makedirs(SCAN_DIR, exist_ok=True)
        os.startfile(SCAN_DIR)


if __name__ == "__main__":
    if not os.environ.get("SCANNERCANOSCAN_SCANIMAGE") and not os.path.exists(SCANIMAGE):
        tk.Tk().withdraw()
        messagebox.showerror("Error", f"scanimage.exe not found:\n{SCANIMAGE}")
        sys.exit(1)
    app = ScannerApp()
    app.mainloop()
