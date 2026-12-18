"""クリップボードを一時的に借りて文章を渡す。元の内容(画像なども)は後で戻す。"""
import ctypes
import time
from contextlib import contextmanager
from ctypes import wintypes

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
for f, res, args in (
        (user32.OpenClipboard, wintypes.BOOL, [wintypes.HWND]),
        (user32.EnumClipboardFormats, wintypes.UINT, [wintypes.UINT]),
        (user32.GetClipboardData, wintypes.HANDLE, [wintypes.UINT]),
        (user32.SetClipboardData, wintypes.HANDLE, [wintypes.UINT, wintypes.HANDLE]),
        (user32.RegisterClipboardFormatW, wintypes.UINT, [wintypes.LPCWSTR]),
        (kernel32.GlobalAlloc, wintypes.HGLOBAL, [wintypes.UINT, ctypes.c_size_t]),
        (kernel32.GlobalSize, ctypes.c_size_t, [wintypes.HGLOBAL]),
        (kernel32.GlobalLock, ctypes.c_void_p, [wintypes.HGLOBAL]),
        (kernel32.GlobalUnlock, wintypes.BOOL, [wintypes.HGLOBAL])):
    f.restype, f.argtypes = res, args

CF_UNICODETEXT = 13
NOT_MEMORY = {2, 3, 9, 14, 0x80, 0x82, 0x83, 0x8E}  # GDIハンドルなど。画像は別形式(DIB)で残る
NO_HISTORY = user32.RegisterClipboardFormatW("ExcludeClipboardContentFromMonitorProcessing")


@contextmanager
def opened():
    for _ in range(50):
        if user32.OpenClipboard(None):
            break
        time.sleep(0.02)
    else:
        raise OSError("クリップボードを開けません")
    try:
        yield
    finally:
        user32.CloseClipboard()


def read_all():
    saved, fmt = [], 0
    with opened():
        while fmt := user32.EnumClipboardFormats(fmt):
            handle = None if fmt in NOT_MEMORY else user32.GetClipboardData(fmt)
            size = kernel32.GlobalSize(handle) if handle else 0
            pointer = kernel32.GlobalLock(handle) if size else None
            if pointer:
                saved.append((fmt, ctypes.string_at(pointer, size)))
                kernel32.GlobalUnlock(handle)
    return saved


def write_all(items):
    with opened():
        user32.EmptyClipboard()
        for fmt, data in items:
            handle = kernel32.GlobalAlloc(2, max(len(data), 1))
            ctypes.memmove(kernel32.GlobalLock(handle), data, len(data))
            kernel32.GlobalUnlock(handle)
            user32.SetClipboardData(fmt, handle)


@contextmanager
def holding(text):
    saved = read_all()
    write_all([(CF_UNICODETEXT, (text + "\0").encode("utf-16-le")), (NO_HISTORY, b"\0")])
    mine = user32.GetClipboardSequenceNumber()
    try:
        yield
    finally:
        if user32.GetClipboardSequenceNumber() == mine:  # 途中で何かコピーされていたら触らない
            write_all(saved)
