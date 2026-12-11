"""Lightweight Windows System Tray icon & .ico helper for silent Rose Desktop App mode."""
import ctypes
from ctypes import wintypes
import logging
import os
import threading
import webbrowser
from typing import Any, Callable, Optional

from src.core.paths import ASSETS_DIR

logger = logging.getLogger("rose.tray")

DEFAULT_ICO_PATH = str(ASSETS_DIR / "rose.ico")


def ensure_rose_ico(
    ico_path: str = DEFAULT_ICO_PATH,
    source_image: Optional[str] = None,
) -> Optional[str]:
    """Generate assets/rose.ico from the Rose icon image.

    Regenerates when the source image is newer than the .ico, so an
    updated icon ships to the tray/shortcut on the next start."""
    candidates = [
        source_image,
        str(ASSETS_DIR / "rose-icon.png"),
        str(ASSETS_DIR / "rose-avatar.png"),
        str(ASSETS_DIR / "avatar-2d" / "Rose-preview.webp"),
    ]
    src = next((c for c in candidates if c and os.path.isfile(c)), None)
    if os.path.isfile(ico_path) and os.path.getsize(ico_path) > 0:
        if not src or os.path.getmtime(ico_path) >= os.path.getmtime(src):
            return ico_path
    if not src:
        return None
    try:
        from PIL import Image

        os.makedirs(os.path.dirname(os.path.abspath(ico_path)), exist_ok=True)
        with Image.open(src) as img:
            rgba = img.convert("RGBA")
            tmp_path = ico_path + ".tmp.ico"
            rgba.save(
                tmp_path,
                format="ICO",
                sizes=[(256, 256), (128, 128), (64, 64), (48, 48), (32, 32), (16, 16)],
            )
            os.replace(tmp_path, ico_path)
        return ico_path
    except Exception as exc:
        logger.debug("Could not generate rose.ico: %s", exc)
        return None


if os.name == "nt":
    _user32 = ctypes.windll.user32
    _shell32 = ctypes.windll.shell32
    _kernel32 = ctypes.windll.kernel32

    WM_USER = 0x0400
    WM_TRAYICON = WM_USER + 20
    WM_DESTROY = 0x0002
    WM_COMMAND = 0x0111
    WM_LBUTTONDBLCLK = 0x0203
    WM_RBUTTONUP = 0x0205

    NIM_ADD = 0x00000000
    NIM_DELETE = 0x00000002
    NIF_MESSAGE = 0x00000001
    NIF_ICON = 0x00000002
    NIF_TIP = 0x00000004

    IMAGE_ICON = 1
    LR_LOADFROMFILE = 0x0010
    IDI_APPLICATION = 32512
    MF_STRING = 0x0000
    MF_SEPARATOR = 0x0800
    TPM_RIGHTBUTTON = 0x0002
    TPM_RETURNCMD = 0x0100

    _ID_OPEN = 1001
    _ID_HUD = 1002
    _ID_VOICE = 1003
    _ID_QUIT = 1004

    WNDPROC = ctypes.WINFUNCTYPE(
        ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
    )

    class _WNDCLASSEXW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.UINT),
            ("style", wintypes.UINT),
            ("lpfnWndProc", WNDPROC),
            ("cbClsExtra", ctypes.c_int),
            ("cbWndExtra", ctypes.c_int),
            ("hInstance", wintypes.HINSTANCE),
            ("hIcon", wintypes.HICON),
            ("hCursor", wintypes.HANDLE),
            ("hbrBackground", wintypes.HBRUSH),
            ("lpszMenuName", wintypes.LPCWSTR),
            ("lpszClassName", wintypes.LPCWSTR),
            ("hIconSm", wintypes.HICON),
        ]

    class _NOTIFYICONDATAW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("hWnd", wintypes.HWND),
            ("uID", wintypes.UINT),
            ("uFlags", wintypes.UINT),
            ("uCallbackMessage", wintypes.UINT),
            ("hIcon", wintypes.HICON),
            ("szTip", wintypes.WCHAR * 128),
            ("dwState", wintypes.DWORD),
            ("dwStateMask", wintypes.DWORD),
            ("szInfo", wintypes.WCHAR * 256),
            ("uVersion", wintypes.UINT),
            ("szInfoTitle", wintypes.WCHAR * 64),
            ("dwInfoFlags", wintypes.DWORD),
        ]

    class _POINT(ctypes.Structure):
        _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]

    _user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    _user32.DefWindowProcW.restype = ctypes.c_ssize_t


class RoseTrayIcon:
    """Pure-Win32 System Tray controller with safe headless/non-Windows no-op."""

    def __init__(
        self,
        dashboard_url: str,
        *,
        on_toggle_hud: Optional[Callable[[], Any]] = None,
        on_toggle_voice: Optional[Callable[[], Any]] = None,
        on_quit: Optional[Callable[[], Any]] = None,
        ico_path: Optional[str] = None,
    ):
        self.dashboard_url = dashboard_url
        self.on_toggle_hud = on_toggle_hud
        self.on_toggle_voice = on_toggle_voice
        self.on_quit = on_quit
        self.ico_path = ico_path or ensure_rose_ico()
        self._thread: Optional[threading.Thread] = None
        self._hwnd: Optional[int] = None
        self._running = False
        self._wndproc_ref = None

    @staticmethod
    def is_disabled() -> bool:
        return (
            os.name != "nt"
            or os.environ.get("ROSE_DISABLE_TRAY", "").strip().lower() in ("1", "true", "yes")
        )

    def start(self) -> bool:
        if self.is_disabled() or self._running:
            return False
        self._running = True
        self._thread = threading.Thread(target=self._run_loop, daemon=True, name="RoseTrayThread")
        self._thread.start()
        return True

    def stop(self) -> None:
        self._running = False
        hwnd = self._hwnd
        if hwnd and os.name == "nt":
            try:
                _user32.PostMessageW(hwnd, WM_DESTROY, 0, 0)
            except Exception:
                pass

    def _run_action_async(self, fn: Optional[Callable[[], Any]]) -> None:
        if callable(fn):
            threading.Thread(target=fn, daemon=True, name="RoseTrayAction").start()

    def _show_menu(self, hwnd: int) -> None:
        menu = _user32.CreatePopupMenu()
        if not menu:
            return
        try:
            _user32.AppendMenuW(menu, MF_STRING, _ID_OPEN, "Open Rose Dashboard")
            _user32.AppendMenuW(menu, MF_STRING, _ID_HUD, "Toggle 2D Rose HUD")
            _user32.AppendMenuW(menu, MF_STRING, _ID_VOICE, "Toggle Voice Live")
            _user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
            _user32.AppendMenuW(menu, MF_STRING, _ID_QUIT, "Quit Rose")
            pt = _POINT()
            _user32.GetCursorPos(ctypes.byref(pt))
            _user32.SetForegroundWindow(hwnd)
            cmd = _user32.TrackPopupMenu(
                menu,
                TPM_RIGHTBUTTON | TPM_RETURNCMD,
                pt.x,
                pt.y,
                0,
                hwnd,
                None,
            )
            if cmd == _ID_OPEN:
                self._run_action_async(lambda: webbrowser.open(self.dashboard_url))
            elif cmd == _ID_HUD:
                self._run_action_async(self.on_toggle_hud)
            elif cmd == _ID_VOICE:
                self._run_action_async(self.on_toggle_voice)
            elif cmd == _ID_QUIT:
                self._running = False
                _user32.PostMessageW(hwnd, WM_DESTROY, 0, 0)
                self._run_action_async(self.on_quit)
        finally:
            _user32.DestroyMenu(menu)

    def _run_loop(self) -> None:
        hinst = _kernel32.GetModuleHandleW(None)
        class_name = f"RoseTrayMsgWnd_{os.getpid()}"

        def _wnd_proc(hwnd, msg, wparam, lparam):
            if msg == WM_TRAYICON:
                event = lparam & 0xFFFF
                if event == WM_LBUTTONDBLCLK:
                    self._run_action_async(lambda: webbrowser.open(self.dashboard_url))
                elif event == WM_RBUTTONUP:
                    self._show_menu(hwnd)
                return 0
            if msg == WM_DESTROY:
                nid = _NOTIFYICONDATAW()
                nid.cbSize = ctypes.sizeof(_NOTIFYICONDATAW)
                nid.hWnd = hwnd
                nid.uID = 1
                _shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(nid))
                _user32.PostQuitMessage(0)
                return 0
            return _user32.DefWindowProcW(hwnd, msg, wparam, lparam)

        self._wndproc_ref = WNDPROC(_wnd_proc)
        wc = _WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(_WNDCLASSEXW)
        wc.lpfnWndProc = self._wndproc_ref
        wc.hInstance = hinst
        wc.lpszClassName = class_name
        atom = _user32.RegisterClassExW(ctypes.byref(wc))
        if not atom:
            self._running = False
            return

        hwnd = _user32.CreateWindowExW(
            0, class_name, "Rose Tray", 0, 0, 0, 0, 0, None, None, hinst, None
        )
        if not hwnd:
            self._running = False
            return
        self._hwnd = hwnd

        hicon = None
        if self.ico_path and os.path.isfile(self.ico_path):
            hicon = _user32.LoadImageW(None, self.ico_path, IMAGE_ICON, 0, 0, LR_LOADFROMFILE)
        if not hicon:
            hicon = _user32.LoadIconW(None, ctypes.cast(IDI_APPLICATION, wintypes.LPCWSTR))

        nid = _NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(_NOTIFYICONDATAW)
        nid.hWnd = hwnd
        nid.uID = 1
        nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
        nid.uCallbackMessage = WM_TRAYICON
        nid.hIcon = hicon
        nid.szTip = "Rose AI Assistant (Double-click to open)"[:127]
        _shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid))

        msg_struct = wintypes.MSG()
        while self._running and _user32.GetMessageW(ctypes.byref(msg_struct), None, 0, 0) > 0:
            _user32.TranslateMessage(ctypes.byref(msg_struct))
            _user32.DispatchMessageW(ctypes.byref(msg_struct))
        self._hwnd = None
        self._running = False
