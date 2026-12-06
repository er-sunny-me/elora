"""Standalone UI Test server & Win32 frameless/color-key launcher in ui_test/."""
import ctypes
import ctypes.wintypes as wt
import functools
import http.server
import os
import subprocess
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from desktop_hud import find_chromium_exe

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

GWL_STYLE = -16
GWL_EXSTYLE = -20
WS_CAPTION = 0x00C00000
WS_THICKFRAME = 0x00040000
WS_EX_LAYERED = 0x00080000
LWA_COLORKEY = 0x00000001
HWND_TOPMOST = -1
SWP_NOMOVE = 0x0002
SWP_NOSIZE = 0x0001
SWP_FRAMECHANGED = 0x0020
SWP_SHOWWINDOW = 0x0040
# Color key in BGR for pure black RGB(0, 0, 0) -> #000000
COLORKEY_BGR = 0x00000000


def _capture_hwnd(hwnd: int, out_path: str) -> None:
    from PIL import Image

    user32 = ctypes.windll.user32
    gdi32 = ctypes.windll.gdi32
    rect = wt.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(rect))
    w = max(100, rect.right - rect.left)
    h = max(100, rect.bottom - rect.top)

    hwnd_dc = user32.GetWindowDC(hwnd)
    mfc_dc = gdi32.CreateCompatibleDC(hwnd_dc)
    bmp = gdi32.CreateCompatibleBitmap(hwnd_dc, w, h)
    old = gdi32.SelectObject(mfc_dc, bmp)
    try:
        # PW_RENDERFULLCONTENT = 2
        ok = user32.PrintWindow(hwnd, mfc_dc, 2)
        if not ok:
            user32.PrintWindow(hwnd, mfc_dc, 0)

        class _BITMAPINFOHEADER(ctypes.Structure):
            _fields_ = [
                ("biSize", wt.DWORD),
                ("biWidth", wt.LONG),
                ("biHeight", wt.LONG),
                ("biPlanes", wt.WORD),
                ("biBitCount", wt.WORD),
                ("biCompression", wt.DWORD),
                ("biSizeImage", wt.DWORD),
                ("biXPelsPerMeter", wt.LONG),
                ("biYPelsPerMeter", wt.LONG),
                ("biClrUsed", wt.DWORD),
                ("biClrImportant", wt.DWORD),
            ]

        bmi = _BITMAPINFOHEADER()
        bmi.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        bmi.biWidth = w
        bmi.biHeight = -h  # top-down
        bmi.biPlanes = 1
        bmi.biBitCount = 32
        bmi.biCompression = 0  # BI_RGB
        buf = ctypes.create_string_buffer(w * h * 4)
        gdi32.GetDIBits(mfc_dc, bmp, 0, h, buf, ctypes.byref(bmi), 0)
        img = Image.frombuffer("RGBA", (w, h), buf, "raw", "BGRA", 0, 1).convert("RGB")
        img.save(out_path)
    finally:
        gdi32.SelectObject(mfc_dc, old)
        gdi32.DeleteObject(bmp)
        gdi32.DeleteDC(mfc_dc)
        user32.ReleaseDC(hwnd, hwnd_dc)


def apply_frameless_transparent(hwnd: int) -> None:
    user32 = ctypes.windll.user32
    gdi32 = ctypes.windll.gdi32
    try:
        user32.SetProcessDPIAware()
    except Exception:
        pass
    style = user32.GetWindowLongW(hwnd, GWL_STYLE)
    style = style & ~WS_CAPTION & ~WS_THICKFRAME
    user32.SetWindowLongW(hwnd, GWL_STYLE, style)
    ex_style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
    user32.SetWindowLongW(hwnd, GWL_EXSTYLE, ex_style | WS_EX_LAYERED)
    user32.SetLayeredWindowAttributes(hwnd, COLORKEY_BGR, 0, LWA_COLORKEY)
    user32.SetWindowPos(
        hwnd,
        HWND_TOPMOST,
        160,
        120,
        280,
        345,
        SWP_FRAMECHANGED | SWP_SHOWWINDOW,
    )
    rect = wt.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(rect))
    w = max(120, rect.right - rect.left)
    h = max(120, rect.bottom - rect.top)
    # Trim Edge/Chrome's custom top caption bar (~38px) & outer shadow border (8px)
    rgn = gdi32.CreateRoundRectRgn(8, 38, w - 8, h - 8, 22, 22)
    user32.SetWindowRgn(hwnd, rgn, True)


def main() -> None:
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=ROOT)
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()

    exe = find_chromium_exe()
    if not exe:
        print("No Chrome/Edge found")
        return
    prof = tempfile.mkdtemp(prefix="elora_ui_test_")
    url = f"http://127.0.0.1:{port}/ui_test/hud_test.html"
    proc = subprocess.Popen(
        [
            exe,
            f"--app={url}",
            f"--user-data-dir={prof}",
            "--window-size=280,345",
            "--disable-gpu-compositing",
            "--no-first-run",
        ]
    )

    user32 = ctypes.windll.user32
    found = [0]

    @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    def enum_cb(hwnd, _):
        if not user32.IsWindowVisible(hwnd):
            return True
        ln = user32.GetWindowTextLengthW(hwnd)
        if ln <= 0:
            return True
        buf = ctypes.create_unicode_buffer(ln + 1)
        user32.GetWindowTextW(hwnd, buf, ln + 1)
        if "Elora HUD UI Test" in (buf.value or ""):
            found[0] = hwnd
            return False
        return True

    for _ in range(40):
        user32.EnumWindows(enum_cb, 0)
        if found[0]:
            apply_frameless_transparent(found[0])
            print(f"PREVIEW_OPEN hwnd={found[0]} url={url}")
            break
        time.sleep(0.2)

    time.sleep(1.5)
    if "--shot" in sys.argv and found[0]:
        idx = sys.argv.index("--shot")
        if idx + 1 < len(sys.argv):
            _capture_hwnd(found[0], sys.argv[idx + 1])
            print(f"SHOT_SAVED {sys.argv[idx + 1]}")

    if "--stay" in sys.argv:
        proc.wait()
    else:
        proc.terminate()
        srv.shutdown()


if __name__ == "__main__":
    main()
