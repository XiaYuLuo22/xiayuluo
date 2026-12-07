"""Windows input and drawing region for the current desktop pet frame."""
import ctypes
from ctypes import wintypes
from functools import lru_cache
import struct


def validate_runs(width, height, runs):
    if (type(width) is not int or type(height) is not int or not 1 <= width <= 640 or not 1 <= height <= 640
            or not isinstance(runs, list) or not 1 <= len(runs) <= 8192):
        raise ValueError('Invalid pet region')
    last_y, last_right = -1, 0
    for run in runs:
        if not isinstance(run, list) or len(run) != 3 or any(type(value) is not int for value in run):
            raise ValueError('Invalid pet region run')
        y, left, right = run
        if not last_y <= y < height or not 0 <= left < right <= width or (y == last_y and left < last_right):
            raise ValueError('Invalid pet region ordering')
        last_y, last_right = y, right


@lru_cache(maxsize=1)
def _window_functions():
    user = ctypes.WinDLL('user32', use_last_error=True)
    gdi = ctypes.WinDLL('gdi32', use_last_error=True)
    set_region = user.SetWindowRgn
    set_region.argtypes = (wintypes.HWND, wintypes.HRGN, wintypes.BOOL)
    make_region = gdi.ExtCreateRegion
    make_region.argtypes = (ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p)
    make_region.restype = wintypes.HRGN
    destroy_region = gdi.DeleteObject
    destroy_region.argtypes = (wintypes.HGDIOBJ,)
    return set_region, make_region, destroy_region


def clear_region(form):
    set_region, _, _ = _window_functions()
    set_region(form.Handle.ToInt64(), None, True)


def apply_region(form, width, height, runs):
    size = form.ClientSize
    if size.Width <= 0 or size.Height <= 0:
        return False
    x, y = size.Width / width, size.Height / height
    rectangles = []
    for row, left, right in runs:
        l, t, r, b = round(left * x), round(row * y), round(right * x), round((row + 1) * y)
        if l < r and t < b:
            rectangles.append(struct.pack('<4i', l, t, r, b))
    if not rectangles:
        return False
    set_region, make_region, destroy_region = _window_functions()
    shape = struct.pack('<4I4i', 32, 1, len(rectangles), 16 * len(rectangles), 0, 0, size.Width, size.Height)
    data = shape + b''.join(rectangles)
    region = make_region(None, len(data), data)
    if not region:
        return False
    if set_region(form.Handle.ToInt64(), region, True):
        return True  # Windows now owns this region.
    destroy_region(region)
    return False
