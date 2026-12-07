from collections.abc import Callable
from ctypes import WinDLL, byref, get_last_error
from ctypes import wintypes as w
import logging
from threading import Event, Thread

from screen_capture import native


log = logging.getLogger(__name__)
HOTKEY_ID = 1
MOD_NOREPEAT = 0x4000
WM_QUIT = 0x0012
WM_HOTKEY = 0x0312


class HotkeyListener(Thread):
    def __init__(self, binding: tuple[int, int], trigger: Callable[[], None], failure: Callable[[int], None]):
        super().__init__(name="panel-hotkey", daemon=True)
        self.binding = binding
        self.trigger = trigger
        self.failure = failure
        self.registered = False
        self._queue_ready = Event()
        self._stopping = Event()
        user = WinDLL("user32", use_last_error=True)
        self._peek = native(user, "PeekMessageW", w.BOOL, w.LPMSG, w.HWND, w.UINT, w.UINT, w.UINT)
        self._register = native(user, "RegisterHotKey", w.BOOL, w.HWND, w.INT, w.UINT, w.UINT)
        self._unregister = native(user, "UnregisterHotKey", w.BOOL, w.HWND, w.INT)
        self._get_message = native(user, "GetMessageW", w.BOOL, w.LPMSG, w.HWND, w.UINT, w.UINT)
        self._post = native(user, "PostThreadMessageW", w.BOOL, w.DWORD, w.UINT, w.WPARAM, w.LPARAM)

    def run(self) -> None:
        message = w.MSG()
        self._peek(byref(message), None, 0, 0, 0)
        self._queue_ready.set()
        if self._stopping.is_set():
            return
        modifiers, key = self.binding
        if not self._register(None, HOTKEY_ID, modifiers | MOD_NOREPEAT, key):
            self.failure(get_last_error())
            return
        self.registered = True
        try:
            while (result := self._get_message(byref(message), None, 0, 0)) > 0:
                if message.message == WM_HOTKEY and message.wParam == HOTKEY_ID:
                    self.trigger()
            if result == -1:
                self.failure(get_last_error())
        finally:
            self._unregister(None, HOTKEY_ID)
            self.registered = False

    def stop(self) -> None:
        self._stopping.set()
        if self._queue_ready.is_set() and self.is_alive():
            self._post(self.native_id, WM_QUIT, 0, 0)
        self.join(timeout=2)
        if self.is_alive():
            log.warning("快捷面板热键线程未能退出")
