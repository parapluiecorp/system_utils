import ctypes
import re
import shutil
import subprocess
import sys
import tkinter as tk
from tkinter import messagebox, ttk
from typing import List, Optional, Tuple


class GammaError(RuntimeError):
    """Raised when a platform gamma backend cannot detect or update displays."""


class GammaBackend:
    """Base interface for platform-specific RGB gamma control."""

    name: str = "Unknown"

    def detect_output(self) -> str:
        raise NotImplementedError

    def apply_gamma(self, red: float, green: float, blue: float) -> None:
        raise NotImplementedError

    def reset_gamma(self) -> None:
        self.apply_gamma(1.0, 1.0, 1.0)


class LinuxXrandrBackend(GammaBackend):
    """X11 gamma backend using `xrandr`."""

    name = "Linux (xrandr)"

    def __init__(self) -> None:
        if not shutil.which("xrandr"):
            raise GammaError(
                "xrandr not found. On Wayland sessions, xrandr gamma control is unsupported."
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

    def apply_gamma(self, red: float, green: float, blue: float) -> None:
        if not self.output_name:
            self.detect_output()
        assert self.output_name is not None

        cmd = [
            "xrandr",
            "--output",
            self.output_name,
            "--gamma",
            f"{red:.2f}:{green:.2f}:{blue:.2f}",
        ]
        try:
            subprocess.run(cmd, check=True)
        except subprocess.CalledProcessError as exc:
            raise GammaError(f"Failed to apply gamma to {self.output_name}.") from exc


class WindowsGdiBackend(GammaBackend):
    """Windows gamma backend using Win32 GDI SetDeviceGammaRamp."""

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
    def _build_ramp(gamma: float) -> "ctypes.Array[ctypes.c_ushort]":
        # Clamp away from zero to avoid division-by-zero / blackouts.
        safe_gamma = max(0.2, min(4.0, gamma))
        ramp_type = ctypes.c_ushort * 256
        ramp = ramp_type()
        inv_gamma = 1.0 / safe_gamma
        for i in range(256):
            normalized = i / 255.0
            value = int((normalized ** inv_gamma) * 65535.0 + 0.5)
            ramp[i] = max(0, min(65535, value))
        return ramp

    def apply_gamma(self, red: float, green: float, blue: float) -> None:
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
                self._build_ramp(red),
                self._build_ramp(green),
                self._build_ramp(blue),
            )
            ok = self._gdi32.SetDeviceGammaRamp(hdc, ctypes.byref(ramp))
            if not ok:
                raise GammaError(
                    "SetDeviceGammaRamp failed (display driver or HDR/ICM may block it)."
                )
        finally:
            self._user32.ReleaseDC(None, hdc)


class MacOSCoreGraphicsBackend(GammaBackend):
    """macOS gamma backend using CoreGraphics display transfer formulas."""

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
    def _gamma_to_formula(gamma: float) -> Tuple[float, float, float]:
        safe_gamma = max(0.2, min(4.0, gamma))
        return (0.0, 1.0, float(safe_gamma))

    def apply_gamma(self, red: float, green: float, blue: float) -> None:
        if self._display_id is None:
            self.detect_output()
        assert self._display_id is not None

        r_min, r_max, r_g = self._gamma_to_formula(red)
        g_min, g_max, g_g = self._gamma_to_formula(green)
        b_min, b_max, b_g = self._gamma_to_formula(blue)

        err = self._cg.CGSetDisplayTransferByFormula(
            self._display_id,
            r_min, r_max, r_g,
            g_min, g_max, g_g,
            b_min, b_max, b_g,
        )
        if err != 0:
            raise GammaError(
                f"CGSetDisplayTransferByFormula returned error {err} "
                "(macOS Night Shift/True Tone or OS version may restrict it)."
            )

    def reset_gamma(self) -> None:
        self._cg.CGDisplayRestoreColorSyncSettings()


def create_backend() -> Tuple[Optional[GammaBackend], Optional[str]]:
    """Instantiate the appropriate gamma backend for the current OS."""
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


class GammaApp(tk.Tk):
    """Cross-platform Tkinter RGB gamma controller."""

    def __init__(self) -> None:
        super().__init__()

        self.title("Gamma Controller")
        self.geometry("390x350")
        self.configure(bg="#1e1e1e")
        self.resizable(False, False)

        self.style = ttk.Style(self)
        self.style.theme_use("clam")
        self.style.configure("TLabel", background="#1e1e1e", foreground="#ffffff", font=("Segoe UI", 10))
        self.style.configure("TButton", background="#333333", foreground="#ffffff", font=("Segoe UI", 10), padding=6)
        self.style.map("TButton", background=[("active", "#444444")])

        self.red = tk.DoubleVar(value=1.00)
        self.green = tk.DoubleVar(value=1.00)
        self.blue = tk.DoubleVar(value=1.00)

        self.backend, self.status_detail = create_backend()
        self._build_ui()

    def _build_ui(self) -> None:
        header = self.status_detail if self.backend else f"Unavailable: {self.status_detail}"
        ttk.Label(self, text=header, wraplength=350, justify="center").pack(pady=(12, 10))

        for label, var in (("Red", self.red), ("Green", self.green), ("Blue", self.blue)):
            row = tk.Frame(self, bg="#1e1e1e")
            row.pack(fill="x", padx=20, pady=6)

            ttk.Label(row, text=label, width=8).pack(side="left")
            val_lbl = ttk.Label(row, text="1.00", width=5)
            val_lbl.pack(side="right")

            scale = ttk.Scale(
                row,
                from_=0.20,
                to=1.50,
                orient="horizontal",
                variable=var,
                command=lambda _v, v=var, lbl=val_lbl: lbl.config(text=f"{v.get():.2f}"),
            )
            scale.pack(side="left", fill="x", expand=True, padx=8)

        btn_row = tk.Frame(self, bg="#1e1e1e")
        btn_row.pack(pady=18)

        apply_btn = ttk.Button(btn_row, text="Apply Gamma", command=self.apply_gamma)
        apply_btn.pack(side="left", padx=6)

        reset_btn = ttk.Button(btn_row, text="Reset", command=self.reset_gamma)
        reset_btn.pack(side="left", padx=6)

        if self.backend is None:
            apply_btn.state(["disabled"])
            reset_btn.state(["disabled"])

    def apply_gamma(self) -> None:
        if self.backend is None:
            return
        try:
            self.backend.apply_gamma(self.red.get(), self.green.get(), self.blue.get())
        except GammaError as exc:
            messagebox.showerror("Gamma Error", str(exc))

    def reset_gamma(self) -> None:
        self.red.set(1.00)
        self.green.set(1.00)
        self.blue.set(1.00)
        if self.backend is None:
            return
        try:
            self.backend.reset_gamma()
        except GammaError as exc:
            messagebox.showerror("Gamma Error", str(exc))


if __name__ == "__main__":
    GammaApp().mainloop()
