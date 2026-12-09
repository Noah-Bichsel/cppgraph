"""Raw terminal input/output for the terminal version, on Unix and on Windows.

Both backends speak the same VT protocol: the UI writes ANSI sequences and reads keys, mouse
reports (SGR 1006) and bracketed paste as text. On Unix that is a raw tty plus select(). On
Windows 10+ the console does the same once virtual-terminal input and output are switched on;
older consoles still deliver plain key events, which are translated to the same sequences.
"""

from __future__ import annotations

import codecs
import os
import sys
import time

ENTER_SEQ = "\x1b[?1049h\x1b[?25l\x1b[?7l\x1b[?1000h\x1b[?1002h\x1b[?1006h\x1b[?2004h\x1b[2J"
LEAVE_SEQ = "\x1b[?2004l\x1b[?1006l\x1b[?1002l\x1b[?1000l\x1b[?7h\x1b[0m\x1b[?25h\x1b[?1049l"


class _Base:
    def __init__(self):
        self.out = sys.stdout
        self.resized = False

    def size(self):
        try:
            sz = os.get_terminal_size(self.out.fileno())
            return max(40, sz.columns), max(12, sz.lines)
        except (OSError, ValueError):
            return 100, 30

    def write(self, s: str):
        data = s.encode("utf-8", "replace")
        fd = self.out.fileno()
        while data:
            try:
                n = os.write(fd, data)
                data = data[n:]
            except InterruptedError:
                continue
            except BlockingIOError:
                time.sleep(0.001)


# ---------------------------------------------------------------------------------------- Unix


class UnixTerminal(_Base):
    def __init__(self):
        super().__init__()
        self.fd = sys.stdin.fileno()
        self.decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self.saved = None
        self.wake_r, self.wake_w = os.pipe()

    def __enter__(self):
        import signal
        import termios
        import tty

        self.saved = termios.tcgetattr(self.fd)
        tty.setraw(self.fd)
        self.write(ENTER_SEQ)
        self.old_winch = signal.signal(signal.SIGWINCH, self._on_winch)
        return self

    def __exit__(self, *exc):
        import signal
        import termios

        self.write(LEAVE_SEQ)
        termios.tcsetattr(self.fd, termios.TCSADRAIN, self.saved)
        signal.signal(signal.SIGWINCH, self.old_winch)

    def suspend(self):
        import termios

        self.write(LEAVE_SEQ)
        termios.tcsetattr(self.fd, termios.TCSADRAIN, self.saved)

    def resume(self):
        import tty

        tty.setraw(self.fd)
        self.write(ENTER_SEQ)

    def _on_winch(self, *_):
        self.resized = True
        self.wake()

    def wake(self):
        try:
            os.write(self.wake_w, b"x")
        except OSError:
            pass

    def read_text(self, timeout: float) -> str | None:
        """Text typed since the last call ('' if none), waiting up to timeout seconds."""
        import select

        try:
            r, _, _ = select.select([self.fd, self.wake_r], [], [], timeout)
        except InterruptedError:
            r = []
        if self.wake_r in r:
            os.read(self.wake_r, 64)
        text = ""
        if self.fd in r:
            text = self.decoder.decode(os.read(self.fd, 8192))
            # A lone ESC may be the start of a sequence: give it a moment.
            if text.endswith("\x1b"):
                r2, _, _ = select.select([self.fd], [], [], 0.03)
                if r2:
                    text += self.decoder.decode(os.read(self.fd, 8192))
        return text


# ---------------------------------------------------------------------------------------- Windows

# Console mode flags
_ENABLE_PROCESSED_INPUT = 0x0001
_ENABLE_LINE_INPUT = 0x0002
_ENABLE_ECHO_INPUT = 0x0004
_ENABLE_WINDOW_INPUT = 0x0008
_ENABLE_MOUSE_INPUT = 0x0010
_ENABLE_QUICK_EDIT_MODE = 0x0040
_ENABLE_EXTENDED_FLAGS = 0x0080
_ENABLE_VIRTUAL_TERMINAL_INPUT = 0x0200
_ENABLE_PROCESSED_OUTPUT = 0x0001
_ENABLE_VIRTUAL_TERMINAL_PROCESSING = 0x0004
_DISABLE_NEWLINE_AUTO_RETURN = 0x0008

_KEY_EVENT = 0x0001
_WINDOW_BUFFER_SIZE_EVENT = 0x0004

# Virtual keys without a character, for consoles that do not send VT sequences themselves.
_VK_SEQ = {
    0x26: "\x1b[A", 0x28: "\x1b[B", 0x27: "\x1b[C", 0x25: "\x1b[D", 0x24: "\x1b[H", 0x23: "\x1b[F",
    0x21: "\x1b[5~", 0x22: "\x1b[6~", 0x2D: "\x1b[2~", 0x2E: "\x1b[3~",
    0x70: "\x1bOP", 0x71: "\x1bOQ", 0x72: "\x1bOR", 0x73: "\x1bOS",
}
_SHIFT_PRESSED = 0x0010


def _win_structs():
    import ctypes
    from ctypes import wintypes

    class KEY_EVENT_RECORD(ctypes.Structure):
        _fields_ = [("bKeyDown", wintypes.BOOL), ("wRepeatCount", wintypes.WORD), ("wVirtualKeyCode", wintypes.WORD),
                    ("wVirtualScanCode", wintypes.WORD), ("UnicodeChar", wintypes.WCHAR),
                    ("dwControlKeyState", wintypes.DWORD)]

    class _EVENT(ctypes.Union):
        _fields_ = [("KeyEvent", KEY_EVENT_RECORD), ("_pad", ctypes.c_byte * 16)]

    class INPUT_RECORD(ctypes.Structure):
        _fields_ = [("EventType", wintypes.WORD), ("Event", _EVENT)]

    return KEY_EVENT_RECORD, INPUT_RECORD


def records_to_text(records) -> tuple[str, bool]:
    """Console INPUT_RECORDs -> (typed text with VT sequences, whether the window was resized)."""
    parts = []
    resized = False
    for rec in records:
        if rec.EventType == _WINDOW_BUFFER_SIZE_EVENT:
            resized = True
            continue
        if rec.EventType != _KEY_EVENT:
            continue
        k = rec.Event.KeyEvent
        if not k.bKeyDown:
            continue
        ch = k.UnicodeChar
        if ch and ch != "\x00":
            parts.append(ch * max(1, k.wRepeatCount))
        elif k.wVirtualKeyCode == 0x09 and k.dwControlKeyState & _SHIFT_PRESSED:
            parts.append("\x1b[Z")
        else:
            seq = _VK_SEQ.get(k.wVirtualKeyCode)
            if seq:
                parts.append(seq * max(1, k.wRepeatCount))
    # Characters outside the BMP arrive as two UTF-16 halves: join them back up.
    text = "".join(parts)
    try:
        text = text.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")
    except UnicodeError:
        pass
    return text, resized


class WindowsTerminal(_Base):
    def __init__(self):
        super().__init__()
        import ctypes
        from ctypes import wintypes

        self.ct, self.wt = ctypes, wintypes
        self.k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self.k32.GetStdHandle.restype = wintypes.HANDLE
        self.k32.CreateEventW.restype = wintypes.HANDLE
        self.hin = self.k32.GetStdHandle(-10)
        self.hout = self.k32.GetStdHandle(-11)
        self.event = self.k32.CreateEventW(None, False, False, None)
        self._, self.INPUT_RECORD = _win_structs()
        self.saved = None
        self.last_size = None

    def _mode(self, h):
        m = self.wt.DWORD()
        self.k32.GetConsoleMode(h, self.ct.byref(m))
        return m.value

    def _raw(self):
        self.k32.SetConsoleOutputCP(65001)
        self.k32.SetConsoleCP(65001)
        out_mode = self.saved[1] | _ENABLE_PROCESSED_OUTPUT | _ENABLE_VIRTUAL_TERMINAL_PROCESSING | _DISABLE_NEWLINE_AUTO_RETURN
        if not self.k32.SetConsoleMode(self.hout, out_mode):
            self.k32.SetConsoleMode(self.hout, self.saved[1] | _ENABLE_PROCESSED_OUTPUT | _ENABLE_VIRTUAL_TERMINAL_PROCESSING)
        in_mode = (self.saved[0] & ~(_ENABLE_LINE_INPUT | _ENABLE_ECHO_INPUT | _ENABLE_PROCESSED_INPUT | _ENABLE_QUICK_EDIT_MODE)
                   ) | _ENABLE_EXTENDED_FLAGS | _ENABLE_WINDOW_INPUT | _ENABLE_MOUSE_INPUT | _ENABLE_VIRTUAL_TERMINAL_INPUT
        if not self.k32.SetConsoleMode(self.hin, in_mode):  # consoles older than Windows 10 1809
            self.k32.SetConsoleMode(self.hin, in_mode & ~_ENABLE_VIRTUAL_TERMINAL_INPUT)

    def _restore(self):
        self.k32.SetConsoleMode(self.hin, self.saved[0])
        self.k32.SetConsoleMode(self.hout, self.saved[1])
        self.k32.SetConsoleOutputCP(self.saved[2])
        self.k32.SetConsoleCP(self.saved[3])

    def __enter__(self):
        self.saved = (self._mode(self.hin), self._mode(self.hout), self.k32.GetConsoleOutputCP(), self.k32.GetConsoleCP())
        self._raw()
        self.write(ENTER_SEQ)
        self.last_size = self.size()
        return self

    def __exit__(self, *exc):
        self.write(LEAVE_SEQ)
        self._restore()

    def suspend(self):
        self.write(LEAVE_SEQ)
        self._restore()

    def resume(self):
        self.k32.FlushConsoleInputBuffer(self.hin)
        self._raw()
        self.write(ENTER_SEQ)

    def wake(self):
        self.k32.SetEvent(self.event)

    def read_text(self, timeout: float) -> str | None:
        handles = (self.wt.HANDLE * 2)(self.hin, self.event)
        self.k32.WaitForMultipleObjects(2, handles, False, max(0, int(timeout * 1000)))
        text = ""
        n = self.wt.DWORD()
        while self.k32.GetNumberOfConsoleInputEvents(self.hin, self.ct.byref(n)) and n.value:
            buf = (self.INPUT_RECORD * min(n.value, 512))()
            got = self.wt.DWORD()
            if not self.k32.ReadConsoleInputW(self.hin, buf, len(buf), self.ct.byref(got)):
                break
            t, resized = records_to_text(buf[:got.value])
            text += t
            self.resized |= resized
        size = self.size()
        if size != self.last_size:
            self.last_size = size
            self.resized = True
        return text


Terminal = WindowsTerminal if sys.platform == "win32" else UnixTerminal
