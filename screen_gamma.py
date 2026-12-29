import ctypes
import re
import shutil
import subprocess
import sys
import tkinter as tk
from tkinter import messagebox, ttk
from typing import List, Optional, Tuple


class GammaError(RuntimeError):
    """Raised when a platform display backend cannot detect or update displays."""


class GammaBackend:
    """Base interface for RGB channel scaling (0..100%) + gamma exponent."""

    name: str = "Unknown"

    def detect_output(self) -> str:
        raise NotImplementedError

    def apply_rgb(
        self,
        red_pct: float,
        green_pct: float,
        blue_pct: float,
        gamma_exp: float = 1.0,
    ) -> None:
        raise NotImplementedError

    def reset_rgb(self) -> None:
        self.apply_rgb(100.0, 100.0, 100.0, 1.0)


class LinuxXrandrBackend(GammaBackend):
    """X11 backend using `xrandr`."""

    name = "Linux (xrandr)"

    def __init__(self) -> None:
        if not shutil.which("xrandr"):
            raise GammaError(
                "xrandr not found. On Wayland sessions, xrandr control is unsupported."
            )
        self.output_name: Optional[str] = None

    def detect_output(self) -> str:
        try:
            result = subprocess.run(
                ["xrandr"],
                capture_output=True,
                text=True,
                check=True,
            )
        except subprocess.CalledProcessError as exc:
            raise GammaError("Failed to run xrandr.") from exc

        connected: List[str] = [
            line.split()[0]
            for line in result.stdout.splitlines()
            if " connected" in line
        ]
        if not connected:
            raise GammaError("No connected displays detected by xrandr.")

        for name in connected:
            if re.match(r"^(eDP|LVDS)", name):
                self.output_name = name
                return name

        self.output_name = connected[0]
        return self.output_name

    @staticmethod
    def _to_xrandr_value(level_pct: float, gamma_exp: float) -> float:
        scale = max(0.10, min(1.0, level_pct / 100.0))
        safe_gamma = max(0.20, min(4.0, gamma_exp))
        return max(0.10, scale * (1.0 / safe_gamma))

    def apply_rgb(
        self,
        red_pct: float,
        green_pct: float,
        blue_pct: float,
        gamma_exp: float = 1.0,
    ) -> None:
        if not self.output_name:
            self.detect_output()
        assert self.output_name is not None

        r = self._to_xrandr_value(red_pct, gamma_exp)
        g = self._to_xrandr_value(green_pct, gamma_exp)
        b = self._to_xrandr_value(blue_pct, gamma_exp)

        cmd = [
            "xrandr",
            "--output",
            self.output_name,
            "--gamma",
            f"{r:.2f}:{g:.2f}:{b:.2f}",
        ]
        try:
            subprocess.run(cmd, check=True)
        except subprocess.CalledProcessError as exc:
            raise GammaError(f"Failed to apply RGB to {self.output_name}.") from exc


class WindowsGdiBackend(GammaBackend):
    """Windows backend using Win32 GDI SetDeviceGammaRamp."""

    name = "Windows (GDI)"

    def __init__(self) -> None:
        self._user32 = ctypes.windll.user32
        self._gdi32 = ctypes.windll.gdi32
        self._device_name = "DISPLAY"

    def detect_output(self) -> str:
        hdc = self._user32.GetDC(None)
        if not hdc:
            raise GammaError("Failed to acquire Windows display device context.")
        self._user32.ReleaseDC(None, hdc)
        return self._device_name

    @staticmethod
    def _build_channel_ramp(
        level_pct: float, gamma_exp: float
    ) -> "ctypes.Array[ctypes.c_ushort]":
        scale = max(0.0, min(1.0, level_pct / 100.0))
        inv_gamma = 1.0 / max(0.20, min(4.0, gamma_exp))
        ramp_type = ctypes.c_ushort * 256
        ramp = ramp_type()
        for i in range(256):
            curved = (i / 255.0) ** inv_gamma
            value = int(curved * scale * 65535.0 + 0.5)
            ramp[i] = max(0, min(65535, value))
        return ramp

    def apply_rgb(
        self,
        red_pct: float,
        green_pct: float,
        blue_pct: float,
        gamma_exp: float = 1.0,
    ) -> None:
        hdc = self._user32.GetDC(None)
        if not hdc:
            raise GammaError("Failed to acquire Windows display device context.")

        try:
            class GammaRamp(ctypes.Structure):
                _fields_ = [
                    ("red", ctypes.c_ushort * 256),
                    ("green", ctypes.c_ushort * 256),
                    ("blue", ctypes.c_ushort * 256),
                ]

            ramp = GammaRamp(
                self._build_channel_ramp(red_pct, gamma_exp),
                self._build_channel_ramp(green_pct, gamma_exp),
                self._build_channel_ramp(blue_pct, gamma_exp),
            )
            ok = self._gdi32.SetDeviceGammaRamp(hdc, ctypes.byref(ramp))
            if not ok:
                raise GammaError(
                    "SetDeviceGammaRamp failed (display driver or HDR/ICM may block it)."
                )
        finally:
            self._user32.ReleaseDC(None, hdc)


class MacOSCoreGraphicsBackend(GammaBackend):
    """macOS backend using CoreGraphics display transfer formulas."""

    name = "macOS (CoreGraphics)"

    def __init__(self) -> None:
        try:
            self._cg = ctypes.CDLL(
                "/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics"
            )
        except OSError as exc:
            raise GammaError("Unable to load CoreGraphics framework.") from exc

        self._cg.CGGetActiveDisplayList.argtypes = [
            ctypes.c_uint32,
            ctypes.POINTER(ctypes.c_uint32),
            ctypes.POINTER(ctypes.c_uint32),
        ]
        self._cg.CGGetActiveDisplayList.restype = ctypes.c_int32

        self._cg.CGSetDisplayTransferByFormula.argtypes = [
            ctypes.c_uint32,
            ctypes.c_float, ctypes.c_float, ctypes.c_float,
            ctypes.c_float, ctypes.c_float, ctypes.c_float,
            ctypes.c_float, ctypes.c_float, ctypes.c_float,
        ]
        self._cg.CGSetDisplayTransferByFormula.restype = ctypes.c_int32

        self._cg.CGDisplayRestoreColorSyncSettings.argtypes = []
        self._cg.CGDisplayRestoreColorSyncSettings.restype = None

        self._display_id: Optional[int] = None

    def detect_output(self) -> str:
        count = ctypes.c_uint32(0)
        err = self._cg.CGGetActiveDisplayList(0, None, ctypes.byref(count))
        if err != 0 or count.value == 0:
            raise GammaError("No active macOS displays found.")

        displays = (ctypes.c_uint32 * count.value)()
        err = self._cg.CGGetActiveDisplayList(count.value, displays, None)
        if err != 0:
            raise GammaError("Failed to query active macOS displays.")

        self._display_id = int(displays[0])
        return f"Display {self._display_id}"

    @staticmethod
    def _to_max_channel(level_pct: float) -> float:
        return max(0.0, min(1.0, level_pct / 100.0))

    def apply_rgb(
        self,
        red_pct: float,
        green_pct: float,
        blue_pct: float,
        gamma_exp: float = 1.0,
    ) -> None:
        if self._display_id is None:
            self.detect_output()
        assert self._display_id is not None

        r_max = self._to_max_channel(red_pct)
        g_max = self._to_max_channel(green_pct)
        b_max = self._to_max_channel(blue_pct)
        g_exp = float(max(0.20, min(4.0, gamma_exp)))

        err = self._cg.CGSetDisplayTransferByFormula(
            self._display_id,
            0.0, r_max, g_exp,
            0.0, g_max, g_exp,
            0.0, b_max, g_exp,
        )
        if err != 0:
            raise GammaError(
                f"CGSetDisplayTransferByFormula returned error {err} "
                "(macOS Night Shift/True Tone or OS version may restrict it)."
            )

    def reset_rgb(self) -> None:
        self._cg.CGDisplayRestoreColorSyncSettings()


def create_backend() -> Tuple[Optional[GammaBackend], Optional[str]]:
    """Instantiate the appropriate RGB backend for the current OS."""
    try:
        if sys.platform.startswith("linux"):
            backend: GammaBackend = LinuxXrandrBackend()
        elif sys.platform == "win32":
            backend = WindowsGdiBackend()
        elif sys.platform == "darwin":
            backend = MacOSCoreGraphicsBackend()
        else:
            return None, f"Unsupported platform: {sys.platform}"

        output = backend.detect_output()
        return backend, output
    except GammaError as exc:
        return None, str(exc)


def temp_pct_to_rgb_multipliers(temp_pct: float) -> Tuple[float, float, float]:
    """Map 0..100% color temperature (2700K warm -> 6500K neutral -> 10000K cool)."""
    t = max(0.0, min(100.0, temp_pct)) / 100.0
    if t < 0.5:
        warm = (0.5 - t) * 2.0  # 1.0 at 0%, 0.0 at 50%
        return (1.0, 1.0 - 0.12 * warm, 1.0 - 0.35 * warm)
    cool = (t - 0.5) * 2.0  # 0.0 at 50%, 1.0 at 100%
    return (1.0 - 0.25 * cool, 1.0 - 0.06 * cool, 1.0)


def gamma_pct_to_exponent(gamma_pct: float) -> float:
    """Map 0..100% gamma slider to exponent (0.40..2.20)."""
    g = max(0.0, min(100.0, gamma_pct)) / 100.0
    return 0.40 + g * 1.80


class GammaApp(tk.Tk):
    """Cross-platform display controller with all controls on 0-100%."""

    def __init__(self) -> None:
        super().__init__()

        self.title("Display Color Controller (0-100%)")
        self.geometry("450x560")
        self.configure(bg="#1e1e1e")
        self.resizable(False, False)

        self.style = ttk.Style(self)
        self.style.theme_use("clam")
        self.style.configure("TLabel", background="#1e1e1e", foreground="#ffffff", font=("Segoe UI", 10))
        self.style.configure("TButton", background="#333333", foreground="#ffffff", font=("Segoe UI", 10), padding=6)
        self.style.map("TButton", background=[("active", "#444444")])

        self.red = tk.DoubleVar(value=100.0)
        self.green = tk.DoubleVar(value=100.0)
        self.blue = tk.DoubleVar(value=100.0)
        self.pixel_pct = tk.DoubleVar(value=100.0)
        self.gamma_pct = tk.DoubleVar(value=50.0)   # ~1.30; use Reset for 1.00 hardware curve
        self.temp_pct = tk.DoubleVar(value=50.0)    # 50% = neutral 6500K
        self.alpha_pct = tk.DoubleVar(value=0.0)    # 0% = overlay off

        self._syncing = False
        self._overlay: Optional[tk.Toplevel] = None
        self._value_labels = {}

        self.backend, self.status_detail = create_backend()
        self._build_ui()
        self._refresh_readouts()

    def _add_pct_row(
        self,
        parent: tk.Widget,
        label: str,
        var: tk.DoubleVar,
        callback,
    ) -> ttk.Label:
        row = tk.Frame(parent, bg="#1e1e1e")
        row.pack(fill="x", padx=20, pady=4)

        ttk.Label(row, text=label, width=14).pack(side="left")
        lbl = ttk.Label(row, text="100%", width=16, anchor="e")
        lbl.pack(side="right")

        scale = ttk.Scale(
            row,
            from_=0.0,
            to=100.0,
            orient="horizontal",
            variable=var,
            command=callback,
        )
        scale.pack(side="left", fill="x", expand=True, padx=6)
        return lbl

    def _build_ui(self) -> None:
        header = self.status_detail if self.backend else f"Unavailable: {self.status_detail}"
        ttk.Label(self, text=header, wraplength=410, justify="center").pack(pady=(12, 8))

        for key, var in (
            ("Red", self.red),
            ("Green", self.green),
            ("Blue", self.blue),
            ("Pixel Max", self.pixel_pct),
            ("Gamma", self.gamma_pct),
            ("Color Temp", self.temp_pct),
            ("Overlay Alpha", self.alpha_pct),
        ):
            self._value_labels[key] = self._add_pct_row(
                self,
                key,
                var,
                lambda _v, k=key: self._on_slider(k),
            )

        preview_row = tk.Frame(self, bg="#1e1e1e")
        preview_row.pack(fill="x", padx=20, pady=(10, 4))
        ttk.Label(preview_row, text="Preview (#RRGGBB)").pack(side="left")
        self.hex_lbl = ttk.Label(preview_row, text="#FFFFFF")
        self.hex_lbl.pack(side="right", padx=(0, 8))
        self.swatch = tk.Canvas(
            preview_row,
            width=44,
            height=22,
            bg="#FFFFFF",
            highlightthickness=1,
            highlightbackground="#666666",
        )
        self.swatch.pack(side="right")

        btn_row = tk.Frame(self, bg="#1e1e1e")
        btn_row.pack(pady=16)

        self.apply_btn = ttk.Button(btn_row, text="Apply", command=self.apply_all)
        self.apply_btn.pack(side="left", padx=6)

        self.reset_btn = ttk.Button(btn_row, text="Reset (100%)", command=self.reset_all)
        self.reset_btn.pack(side="left", padx=6)

        if self.backend is None:
            self.apply_btn.state(["disabled"])

        self.protocol("WM_DELETE_WINDOW", self._on_close)

    def _effective_rgb_pct(self) -> Tuple[float, float, float]:
        t_r, t_g, t_b = temp_pct_to_rgb_multipliers(self.temp_pct.get())
        px_scale = max(0.0, min(100.0, self.pixel_pct.get())) / 100.0
        r = max(0.0, min(100.0, self.red.get() * px_scale * t_r))
        g = max(0.0, min(100.0, self.green.get() * px_scale * t_g))
        b = max(0.0, min(100.0, self.blue.get() * px_scale * t_b))
        return r, g, b

    def _refresh_readouts(self) -> None:
        r, g, b = self._effective_rgb_pct()
        r_px = int(round(r / 100.0 * 255))
        g_px = int(round(g / 100.0 * 255))
        b_px = int(round(b / 100.0 * 255))
        hex_color = f"#{r_px:02X}{g_px:02X}{b_px:02X}"

        self._value_labels["Red"].config(text=f"{round(self.red.get())}% ({int(round(self.red.get()*2.55))})")
        self._value_labels["Green"].config(text=f"{round(self.green.get())}% ({int(round(self.green.get()*2.55))})")
        self._value_labels["Blue"].config(text=f"{round(self.blue.get())}% ({int(round(self.blue.get()*2.55))})")
        self._value_labels["Pixel Max"].config(text=f"{round(self.pixel_pct.get())}% ({int(round(self.pixel_pct.get()*2.55))})")

        g_exp = gamma_pct_to_exponent(self.gamma_pct.get())
        self._value_labels["Gamma"].config(text=f"{round(self.gamma_pct.get())}% ({g_exp:.2f})")

        temp_k = int(round(2700 + (self.temp_pct.get() / 100.0) * (10000 - 2700)))
        self._value_labels["Color Temp"].config(text=f"{round(self.temp_pct.get())}% ({temp_k}K)")
        self._value_labels["Overlay Alpha"].config(text=f"{round(self.alpha_pct.get())}%")

        self.hex_lbl.config(text=hex_color)
        self.swatch.configure(bg=hex_color)

    def _on_slider(self, key: str) -> None:
        if self._syncing:
            return
        self._syncing = True
        try:
            if key == "Pixel Max":
                val = self.pixel_pct.get()
                self.red.set(val)
                self.green.set(val)
                self.blue.set(val)
            self._refresh_readouts()
            self._sync_overlay(hex_color=self.hex_lbl.cget("text"))
        finally:
            self._syncing = False

    def _sync_overlay(self, hex_color: str) -> None:
        alpha = max(0.0, min(1.0, self.alpha_pct.get() / 100.0 * 0.6))
        if alpha <= 0.01:
            if self._overlay is not None:
                self._overlay.destroy()
                self._overlay = None
            return

        if self._overlay is None:
            win = tk.Toplevel(self)
            win.overrideredirect(True)
            win.attributes("-topmost", True)
            win.geometry(f"{win.winfo_screenwidth()}x{win.winfo_screenheight()}+0+0")
            try:
                win.wm_attributes("-transparentcolor", "")
            except tk.TclError:
                pass
            self._overlay = win

        self._overlay.configure(bg=hex_color)
        try:
            self._overlay.attributes("-alpha", alpha)
        except tk.TclError:
            pass

    def apply_all(self) -> None:
        r, g, b = self._effective_rgb_pct()
        g_exp = gamma_pct_to_exponent(self.gamma_pct.get())
        self._refresh_readouts()
        self._sync_overlay(self.hex_lbl.cget("text"))

        if self.backend is None:
            return
        try:
            self.backend.apply_rgb(r, g, b, gamma_exp=g_exp)
        except GammaError as exc:
            messagebox.showerror("Display Error", str(exc))

    def reset_all(self) -> None:
        self._syncing = True
        try:
            self.red.set(100.0)
            self.green.set(100.0)
            self.blue.set(100.0)
            self.pixel_pct.set(100.0)
            self.gamma_pct.set(50.0)
            self.temp_pct.set(50.0)
            self.alpha_pct.set(0.0)
            self._refresh_readouts()
            self._sync_overlay("#FFFFFF")
        finally:
            self._syncing = False

        if self.backend is None:
            return
        try:
            self.backend.reset_rgb()
        except GammaError as exc:
            messagebox.showerror("Display Error", str(exc))

    def _on_close(self) -> None:
        if self._overlay is not None:
            self._overlay.destroy()
            self._overlay = None
        self.destroy()


if __name__ == "__main__":
    GammaApp().mainloop()
