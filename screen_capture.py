from ctypes import Structure, WinDLL, WINFUNCTYPE, byref, c_long, c_void_p, create_unicode_buffer, sizeof
from ctypes import wintypes as w
from io import BytesIO
import logging
from ntpath import basename
import os
from pathlib import Path
import subprocess
from urllib.parse import urlsplit

from mss import MSS, ScreenShotError
from PIL import Image, ImageDraw

from aw_tracker import Context
from config import CaptureSettings


log = logging.getLogger(__name__)
Rect = tuple[int, int, int, int]


class MonitorInfo(Structure):
    _fields_ = [("size", w.DWORD), ("monitor", w.RECT), ("work", w.RECT), ("flags", w.DWORD)]


def native(dll, name, result, *arguments):
    function = getattr(dll, name)
    function.restype = result
    function.argtypes = arguments
    return function


def enable_dpi_awareness() -> None:
    native(WinDLL("user32"), "SetProcessDpiAwarenessContext", w.BOOL, c_void_p)(c_void_p(-4))


def rect(bounds: w.RECT) -> Rect:
    return bounds.left, bounds.top, bounds.right, bounds.bottom


def intersection(a: Rect, b: Rect) -> Rect | None:
    result = max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])
    return result if result[0] < result[2] and result[1] < result[3] else None


def _normalize_host(netloc: str) -> str:
    host = netloc.casefold()
    return host[4:] if host.startswith("www.") else host


def browser_address_matches(hwnd: int, expected: str) -> bool:
    script = rf"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes
$a = [System.Windows.Automation.AutomationElement]
$window = $a::FromHandle([IntPtr]{hwnd})
$descendants = [System.Windows.Automation.TreeScope]::Descendants
$rootType = [System.Windows.Automation.PropertyCondition]::new($a::ClassNameProperty, 'BrowserRootView')
$view = $window.FindFirst($descendants, $rootType)
if ($null -eq $view) {{ $view = $window }}
$barType = [System.Windows.Automation.PropertyCondition]::new($a::ClassNameProperty, 'OmniboxViewViews')
$bar = $view.FindFirst($descendants, $barType)
if ($null -eq $bar -or $bar.Current.HasKeyboardFocus -or $bar.Current.IsOffscreen) {{ exit 2 }}
$pattern = $bar.GetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern)
[Console]::Write($pattern.Current.Value)
"""
    powershell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    try:
        result = subprocess.run([str(powershell), "-NoProfile", "-NonInteractive", "-Command", script],
                                capture_output=True, encoding="utf-8", errors="replace", timeout=5,
                                creationflags=subprocess.CREATE_NO_WINDOW)
        value = result.stdout.strip()
        if result.returncode or not value:
            return False
        want = urlsplit(expected)
        actual = urlsplit(value if "://" in value else f"{want.scheme}://{value}")
        return (
            actual.scheme == want.scheme
            and _normalize_host(actual.netloc) == _normalize_host(want.netloc)
            and (actual.path or "/") == (want.path or "/")
            and actual.query == want.query
        )
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return False


class ScreenCapture:
    def __init__(self, settings: CaptureSettings):
        self.settings = settings
        user = WinDLL("user32", use_last_error=True)
        kernel = WinDLL("kernel32", use_last_error=True)
        dwm = WinDLL("dwmapi")
        self.foreground = native(user, "GetForegroundWindow", w.HWND)
        self.text = native(user, "GetWindowTextW", w.INT, w.HWND, w.LPWSTR, w.INT)
        self.thread = native(user, "GetWindowThreadProcessId", w.DWORD, w.HWND, c_void_p)
        self.open_process = native(kernel, "OpenProcess", w.HANDLE, w.DWORD, w.BOOL, w.DWORD)
        self.process_path = native(kernel, "QueryFullProcessImageNameW", w.BOOL, w.HANDLE, w.DWORD, w.LPWSTR, c_void_p)
        self.close = native(kernel, "CloseHandle", w.BOOL, w.HANDLE)
        self.monitor = native(user, "MonitorFromWindow", w.HMONITOR, w.HWND, w.DWORD)
        self.monitor_info = native(user, "GetMonitorInfoW", w.BOOL, w.HMONITOR, c_void_p)
        self.client_rect = native(user, "GetClientRect", w.BOOL, w.HWND, c_void_p)
        self.client_to_screen = native(user, "ClientToScreen", w.BOOL, w.HWND, c_void_p)
        self.get_rect = native(user, "GetWindowRect", w.BOOL, w.HWND, c_void_p)
        self.visible = native(user, "IsWindowVisible", w.BOOL, w.HWND)
        self.minimized = native(user, "IsIconic", w.BOOL, w.HWND)
        self.style = native(user, "GetWindowLongW", c_long, w.HWND, w.INT)
        self.relative = native(user, "GetWindow", w.HWND, w.HWND, w.UINT)
        self.layered_attrs = native(user, "GetLayeredWindowAttributes", w.BOOL, w.HWND, c_void_p, c_void_p, c_void_p)
        self.dwm_attribute = native(dwm, "DwmGetWindowAttribute", c_long, w.HWND, w.DWORD, c_void_p, w.DWORD)
        self.child_callback = WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
        self.enum_children = native(user, "EnumChildWindows", w.BOOL, w.HWND, self.child_callback, w.LPARAM)
        self.own_pid = os.getpid()
        self._last_skip = ""

    @property
    def last_skip(self) -> str:
        return self._last_skip

    def _log_skip(self, reason: str) -> None:
        if reason != self._last_skip:
            self._last_skip = reason
            log.info("本次跳过白名单截图 | %s", reason)

    def _process_image(self, pid: int) -> str:
        process = self.open_process(0x1000, False, pid)
        if not process:
            return ""
        path = create_unicode_buffer(32768)
        size = w.DWORD(len(path))
        try:
            if not self.process_path(process, 0, path, byref(size)):
                return ""
            return path.value
        finally:
            self.close(process)

    def _process_name(self, pid: int) -> str:
        image = self._process_image(pid)
        return basename(image) if image else ""

    def _is_ignored_overlay(self, name: str) -> bool:
        return bool(name) and name.casefold() in self.settings.ignore_overlay_processes

    def _is_invisible_overlay(self, hwnd: int) -> bool:
        ex_style = self.style(hwnd, -20)
        if not (ex_style & 0x80000):  # WS_EX_LAYERED
            return False
        color_key = w.DWORD()
        alpha = w.BYTE()
        flags = w.DWORD()
        if self.layered_attrs(hwnd, byref(color_key), byref(alpha), byref(flags)):
            return bool(flags.value & 0x2) and alpha.value == 0
        return False

    def _identity(self, hwnd: int, context: Context) -> int | None:
        pid = w.DWORD()
        self.thread(hwnd, byref(pid))
        process = self.open_process(0x1000, False, pid.value)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not process:
            return None
        path = create_unicode_buffer(32768)
        size = w.DWORD(len(path))
        try:
            if not self.process_path(process, 0, path, byref(size)):
                return None
        finally:
            self.close(process)
        title = create_unicode_buffer(2048)
        self.text(hwnd, title, len(title))
        if title.value and title.value == context.title and basename(path.value).casefold() == context.app.casefold():
            return pid.value
        return None

    def _is_translucent(self, hwnd: int) -> bool:
        ex_style = self.style(hwnd, -20)
        if ex_style & 0x20:  # WS_EX_TRANSPARENT
            return True
        if not (ex_style & 0x80000):  # WS_EX_LAYERED
            return False
        color_key = w.DWORD()
        alpha = w.BYTE()
        flags = w.DWORD()
        if not self.layered_attrs(hwnd, byref(color_key), byref(alpha), byref(flags)):
            return True
        return bool(flags.value & 0x1) or (bool(flags.value & 0x2) and alpha.value < 255)

    def _area(self, hwnd: int, pid: int) -> Rect | None:
        if not self.visible(hwnd) or self.minimized(hwnd) or self._is_translucent(hwnd):
            self._log_skip("窗口不可见或半透明")
            return None
        monitor = self.monitor(hwnd, 0)
        info = MonitorInfo()
        info.size = sizeof(info)
        client = w.RECT()
        origin = w.POINT()
        if (not monitor or not self.monitor_info(monitor, byref(info))
                or not self.client_rect(hwnd, byref(client)) or not self.client_to_screen(hwnd, byref(origin))):
            return None
        # Keep rounded DWM corners and the system taskbar outside the capture region.
        area = intersection((origin.x + 12, origin.y + 12, origin.x + client.right - 12,
                             origin.y + client.bottom - 12), rect(info.work))
        if not area:
            return None
        above = hwnd
        for _ in range(512):
            above = self.relative(above, 3)  # GW_HWNDPREV
            if not above:
                break
            if not self.visible(above) or self.minimized(above):
                continue
            cloaked = w.DWORD()
            if not self.dwm_attribute(above, 14, byref(cloaked), sizeof(cloaked)) and cloaked.value:
                continue
            above_pid = w.DWORD()
            self.thread(above, byref(above_pid))
            if above_pid.value == pid or above_pid.value == self.own_pid or self._is_invisible_overlay(above):
                continue
            bounds = w.RECT()
            if not self.get_rect(above, byref(bounds)) or intersection(area, rect(bounds)):
                blocker = self._process_name(above_pid.value)
                if self._is_ignored_overlay(blocker):
                    continue
                self._log_skip(f"上方存在遮挡窗口 ({blocker or f'PID {above_pid.value}'})")
                return None
        if above:
            return None

        main_image = self._process_image(pid)
        main_key = main_image.casefold()
        image_cache: dict[int, str] = {pid: main_image}
        foreign_child = ""

        def child_image(other_pid: int) -> str:
            cached = image_cache.get(other_pid)
            if cached is None:
                cached = self._process_image(other_pid)
                image_cache[other_pid] = cached
            return cached

        def same_executable(other_pid: int) -> bool:
            if other_pid == pid:
                return True
            if not main_key:
                return False
            other = child_image(other_pid)
            return bool(other) and other.casefold() == main_key

        @self.child_callback
        def check_child(child, parameter):
            nonlocal foreign_child
            child_pid = w.DWORD()
            self.thread(child, byref(child_pid))
            if not same_executable(child_pid.value) and self.visible(child):
                bounds = w.RECT()
                if not self.get_rect(child, byref(bounds)) or intersection(area, rect(bounds)):
                    other = child_image(child_pid.value)
                    foreign_child = basename(other) if other else f"PID {child_pid.value}"
            return not foreign_child

        self.enum_children(hwnd, check_child, 0)
        if foreign_child:
            self._log_skip(f"目标窗口内存在外部进程子窗口 ({foreign_child})")
            return None
        return area

    def capture(self, context: Context) -> bytes | None:
        if not self.settings.enabled or context.kind != "work":
            return None
        hwnd = self.foreground()
        pid = self._identity(hwnd, context) if hwnd else None
        if not pid:
            self._log_skip(f"前台窗口与当前工作记录不匹配 ({context.app})")
            return None
        if context.browser and not browser_address_matches(hwnd, context.capture_url):
            self._log_skip(f"浏览器地址栏未通过校验 ({context.app})")
            return None
        try:
            with MSS(backend="gdi") as mss:
                area = self._area(hwnd, pid)
                if not area or self.foreground() != hwnd or self._identity(hwnd, context) != pid:
                    return None
                shot = mss.grab(area)
                if (self.foreground() != hwnd or self._identity(hwnd, context) != pid
                        or self._area(hwnd, pid) != area):
                    return None
                image = Image.frombytes("RGB", shot.size, shot.rgb)
            self._last_skip = ""
            return encode_jpeg(image, self.settings)
        except (OSError, ScreenShotError):
            log.warning("Windows 未能读取白名单窗口，本次已跳过截图")
            return None


def encode_jpeg(image: Image.Image, settings: CaptureSettings) -> bytes:
    image.thumbnail((settings.max_edge, settings.max_edge), Image.Resampling.LANCZOS)
    buffer = BytesIO()
    image.save(buffer, format="JPEG", quality=settings.jpeg_quality)
    return buffer.getvalue()


def demo_frame(settings: CaptureSettings) -> bytes:
    image = Image.new("RGB", (640, 260), "#eff3f8")
    draw = ImageDraw.Draw(image)
    draw.text((35, 48), "ledger.py - Visual Studio Code", fill="#172433", font_size=25)
    draw.text((35, 110), "SELECT SUM(amount_cents) FROM redemptions;", fill="#172433", font_size=19)
    draw.text((35, 164), "Read and verify redemption totals", fill="#172433", font_size=19)
    return encode_jpeg(image, settings)
