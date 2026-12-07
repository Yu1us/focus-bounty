from ctypes import WinDLL, WINFUNCTYPE, byref, c_long, c_void_p, create_unicode_buffer, sizeof
from ctypes import wintypes as w
from dataclasses import dataclass
import logging
from ntpath import basename
import os

from aw_tracker import Context
from screen_capture import native


log = logging.getLogger(__name__)
SW_MINIMIZE = 6
SW_RESTORE = 9
GA_ROOT = 2
GWL_EXSTYLE = -20
WS_EX_TOOLWINDOW = 0x00000080
DWMWA_CLOAKED = 14


@dataclass(frozen=True)
class WindowRef:
    hwnd: int
    pid: int
    app: str
    title: str
    browser: str = ""


class WindowController:
    def __init__(self) -> None:
        user = WinDLL("user32", use_last_error=True)
        kernel = WinDLL("kernel32", use_last_error=True)
        dwm = WinDLL("dwmapi")
        self.own_pid = os.getpid()
        self._foreground = native(user, "GetForegroundWindow", w.HWND)
        self._is_window = native(user, "IsWindow", w.BOOL, w.HWND)
        self._is_visible = native(user, "IsWindowVisible", w.BOOL, w.HWND)
        self._is_iconic = native(user, "IsIconic", w.BOOL, w.HWND)
        self._text = native(user, "GetWindowTextW", w.INT, w.HWND, w.LPWSTR, w.INT)
        self._text_len = native(user, "GetWindowTextLengthW", w.INT, w.HWND)
        self._thread_pid = native(user, "GetWindowThreadProcessId", w.DWORD, w.HWND, c_void_p)
        self._style = native(user, "GetWindowLongW", c_long, w.HWND, w.INT)
        self._show_window = native(user, "ShowWindow", w.BOOL, w.HWND, w.INT)
        self._show_window_async = native(user, "ShowWindowAsync", w.BOOL, w.HWND, w.INT)
        self._set_foreground = native(user, "SetForegroundWindow", w.BOOL, w.HWND)
        self._bring_to_top = native(user, "BringWindowToTop", w.BOOL, w.HWND)
        self._attach_thread_input = native(user, "AttachThreadInput", w.BOOL, w.DWORD, w.DWORD, w.BOOL)
        self._ancestor = native(user, "GetAncestor", w.HWND, w.HWND, w.UINT)
        self._enum_callback = WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
        self._enum_windows = native(user, "EnumWindows", w.BOOL, self._enum_callback, w.LPARAM)
        self._dwm_attribute = native(dwm, "DwmGetWindowAttribute", c_long, w.HWND, w.DWORD, c_void_p, w.DWORD)
        self._open_process = native(kernel, "OpenProcess", w.HANDLE, w.DWORD, w.BOOL, w.DWORD)
        self._process_path = native(kernel, "QueryFullProcessImageNameW", w.BOOL, w.HANDLE, w.DWORD, w.LPWSTR, c_void_p)
        self._close = native(kernel, "CloseHandle", w.BOOL, w.HANDLE)
        self._current_thread_id = native(kernel, "GetCurrentThreadId", w.DWORD)

    def _process_name(self, pid: int) -> str:
        if pid <= 0:
            return ""
        process = self._open_process(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not process:
            return ""
        buf = create_unicode_buffer(32768)
        size = w.DWORD(len(buf))
        try:
            if not self._process_path(process, 0, buf, byref(size)):
                return ""
            return basename(buf.value)
        finally:
            self._close(process)

    def _window_title(self, hwnd: int) -> str:
        length = self._text_len(hwnd)
        if length <= 0:
            return ""
        buf = create_unicode_buffer(min(length + 1, 2048))
        self._text(hwnd, buf, len(buf))
        return buf.value

    def _is_cloaked(self, hwnd: int) -> bool:
        cloaked = w.DWORD()
        return not self._dwm_attribute(hwnd, DWMWA_CLOAKED, byref(cloaked), sizeof(cloaked)) and bool(cloaked.value)

    def _describe(self, hwnd: int, browser: str = "") -> WindowRef | None:
        if not hwnd or not self._is_window(hwnd):
            return None
        root = self._ancestor(hwnd, GA_ROOT) or hwnd
        pid = w.DWORD()
        self._thread_pid(root, byref(pid))
        if pid.value == 0 or pid.value == self.own_pid:
            return None
        app = self._process_name(pid.value)
        if not app:
            return None
        return WindowRef(int(root), int(pid.value), app, self._window_title(root), browser)

    def current_foreground(self, browser: str = "") -> WindowRef | None:
        hwnd = self._foreground()
        return self._describe(hwnd, browser) if hwnd else None

    def is_valid(self, ref: WindowRef | None) -> bool:
        if ref is None or not ref.hwnd or not self._is_window(ref.hwnd):
            return False
        pid = w.DWORD()
        self._thread_pid(ref.hwnd, byref(pid))
        if pid.value == 0 or pid.value == self.own_pid:
            return False
        if pid.value != ref.pid:
            return False
        app = self._process_name(pid.value)
        return bool(app) and app.casefold() == ref.app.casefold()

    def find_window(self, app: str, title: str = "", browser: str = "") -> WindowRef | None:
        target_app = app.strip().casefold()
        if not target_app:
            return None
        target_title = title.strip().casefold()
        exact: list[WindowRef] = []
        partial: list[WindowRef] = []
        any_match: list[WindowRef] = []

        @self._enum_callback
        def collect(hwnd, _param):
            if not self._is_visible(hwnd) or self._is_cloaked(hwnd):
                return True
            if self._style(hwnd, GWL_EXSTYLE) & WS_EX_TOOLWINDOW:
                return True
            ref = self._describe(hwnd, browser)
            if ref is None or ref.app.casefold() != target_app:
                return True
            any_match.append(ref)
            if target_title:
                actual = ref.title.strip().casefold()
                if actual == target_title:
                    exact.append(ref)
                elif target_title in actual or actual in target_title:
                    partial.append(ref)
            return True

        self._enum_windows(collect, 0)
        for bucket in (exact, partial, any_match):
            if bucket:
                return bucket[0]
        return None

    def capture_matching_window(self, context: Context) -> WindowRef | None:
        fg = self.current_foreground(context.browser)
        if fg is not None and fg.app.casefold() == context.app.casefold():
            return fg
        return self.find_window(context.app, context.title, context.browser)

    def activate(self, hwnd: int) -> bool:
        hwnd = self._ancestor(hwnd, GA_ROOT) or hwnd
        if not self._is_window(hwnd):
            return False
        if self._is_iconic(hwnd):
            self._show_window(hwnd, SW_RESTORE)
        self._bring_to_top(hwnd)
        if self._set_foreground(hwnd) and self._foreground() == hwnd:
            return True
        fg = self._foreground()
        fg_thread = self._thread_pid(fg, None) if fg else 0
        target_thread = self._thread_pid(hwnd, None)
        my_thread = self._current_thread_id()
        attached_fg = bool(fg_thread and fg_thread != my_thread and self._attach_thread_input(my_thread, fg_thread, True))
        attached_target = bool(
            target_thread and target_thread != my_thread and target_thread != fg_thread
            and self._attach_thread_input(my_thread, target_thread, True)
        )
        try:
            self._bring_to_top(hwnd)
            self._set_foreground(hwnd)
        finally:
            if attached_target:
                self._attach_thread_input(my_thread, target_thread, False)
            if attached_fg:
                self._attach_thread_input(my_thread, fg_thread, False)
        return self._foreground() == hwnd

    def should_minimize_distraction(self, distraction: WindowRef | None, work: WindowRef | None) -> bool:
        if distraction is None or not self.is_valid(distraction):
            return False
        if work is not None and distraction.hwnd == work.hwnd:
            # Same window (e.g., tabs in the same browser window): do not minimize.
            return False
        if work is None and distraction.browser:
            # Unknown work window and distraction is a browser: avoid minimizing potentially shared browser.
            return False
        return True

    def return_to_work(
        self,
        work_ref: WindowRef | None,
        distraction_ref: WindowRef | None = None,
        *,
        fallback_app: str = "",
        fallback_title: str = "",
        fallback_browser: str = "",
    ) -> bool:
        target = work_ref if self.is_valid(work_ref) else None
        if target is None and fallback_app:
            target = self.find_window(fallback_app, fallback_title, fallback_browser)
        switched = False
        if target is not None:
            switched = self.activate(target.hwnd)
            log.info("切回工作窗口 | app=%s hwnd=%s ok=%s", target.app, target.hwnd, switched)
        else:
            log.info("未找到可切回的工作窗口 | fallback_app=%s", fallback_app)
        if self.should_minimize_distraction(distraction_ref, target):
            assert distraction_ref is not None
            self._show_window_async(distraction_ref.hwnd, SW_MINIMIZE)
            log.info("已最小化独立娱乐窗口 | app=%s hwnd=%s", distraction_ref.app, distraction_ref.hwnd)
        return switched
