"""Pure ctypes bindings for macOS CoreFoundation, CoreGraphics, ColorSync, ApplicationServices, and SkyLight."""

from __future__ import annotations

import ctypes
from ctypes import (
    POINTER,
    Structure,
    byref,
    c_bool,
    c_char_p,
    c_double,
    c_int32,
    c_int64,
    c_long,
    c_uint8,
    c_uint16,
    c_uint32,
    c_uint64,
    c_ulong,
    c_void_p,
)
import sys
import threading
import weakref
from collections.abc import Callable, Iterable
from typing import Any

# CoreFoundation / CoreGraphics constants
kCFStringEncodingUTF8 = 0x08000100
kCFNumberSInt32Type = 3
kCFNumberSInt64Type = 4
kCFNumberFloat64Type = 6

kCGWindowListOptionAll = 0
kCGWindowListOptionOnScreenOnly = 1
kCGWindowListExcludeDesktopElements = 16

kCGEventSourceStatePrivate = -1
kCGEventSourceStateCombinedSessionState = 0
kCGEventSourceStateHIDSystemState = 1
kCGAnyInputEventType = 0xFFFFFFFF

kCGHIDEventTap = 0
kCGMouseButtonLeft = 0
kCGEventLeftMouseDown = 1
kCGEventLeftMouseUp = 2
kCGEventMouseMoved = 5
kCGEventLeftMouseDragged = 6
kCGEventKeyDown = 10

kCGEventTapDisabledByTimeout = 0xFFFFFFFE
kCGEventTapDisabledByUserInput = 0xFFFFFFFF

kCGSessionEventTap = 1
kCGHeadInsertEventTap = 0
kCGEventTapOptionListenOnly = 1

kCGEventFlagMaskShift = 1 << 17
kCGEventFlagMaskControl = 1 << 18
kCGEventFlagMaskAlternate = 1 << 19
kCGEventFlagMaskCommand = 1 << 20

kCGKeyboardEventAutorepeat = 8
kCGKeyboardEventKeycode = 9
KEY_ESCAPE = 53

kCGMouseEventClickState = 1
kCGMouseEventDeltaX = 4
kCGMouseEventDeltaY = 5

kAXErrorSuccess = 0
kAXValueTypeCGPoint = 1
kAXValueTypeCGSize = 2
kAXValueTypeCGRect = 3

# SkyLight selector mask: includes user + current + other Spaces
kCGSSpaceIncludesAll = 7


class MacOSFrameworkUnavailableError(RuntimeError):
    """Raised when required macOS system frameworks cannot be loaded."""


class SkyLightUnavailableError(MacOSFrameworkUnavailableError):
    """Raised when the private SkyLight framework or its Space symbols are unavailable."""


class CGPoint(Structure):
    """2D CoreGraphics point."""

    _fields_ = [("x", c_double), ("y", c_double)]


class CGSize(Structure):
    """2D CoreGraphics size."""

    _fields_ = [("width", c_double), ("height", c_double)]


class CGRect(Structure):
    """CoreGraphics rectangle with top-left origin."""

    _fields_ = [("origin", CGPoint), ("size", CGSize)]


CGDisplayReconfigurationCallBack = ctypes.CFUNCTYPE(None, c_uint32, c_uint32, c_void_p)
CGEventTapCallBack = ctypes.CFUNCTYPE(c_void_p, c_void_p, c_uint32, c_void_p, c_void_p)

_framework_lock = threading.Lock()
_frameworks_loaded = False
_skylight_loaded = False

_cf: Any = None
_cg: Any = None
_cs: Any = None
_ax: Any = None
_sl: Any = None

_kCFTypeArrayCallBacks: Any = None
_kCFTypeDictionaryKeyCallBacks: Any = None
_kCFTypeDictionaryValueCallBacks: Any = None
_kCFBooleanTrue: Any = None
_kCFBooleanFalse: Any = None
_kCFRunLoopDefaultMode: Any = None
_kAXTrustedCheckOptionPrompt: Any = None

_TID_ARRAY = 0
_TID_DICT = 0
_TID_STRING = 0
_TID_NUMBER = 0
_TID_BOOL = 0
_TID_UUID = 0
_TID_NULL = 0
_TID_DATA = 0
_TID_AX_ELEMENT = 0
_TID_AX_VALUE = 0


def _ensure_frameworks() -> None:
    """Lazily load and bind CoreFoundation, CoreGraphics, ColorSync, and ApplicationServices."""
    global _frameworks_loaded
    global _cf, _cg, _cs, _ax
    global _kCFTypeArrayCallBacks, _kCFTypeDictionaryKeyCallBacks, _kCFTypeDictionaryValueCallBacks
    global _kCFBooleanTrue, _kCFBooleanFalse, _kCFRunLoopDefaultMode, _kAXTrustedCheckOptionPrompt
    global _TID_ARRAY, _TID_DICT, _TID_STRING, _TID_NUMBER, _TID_BOOL, _TID_UUID, _TID_NULL
    global _TID_DATA, _TID_AX_ELEMENT, _TID_AX_VALUE

    if _frameworks_loaded:
        return

    with _framework_lock:
        if _frameworks_loaded:
            return
        try:
            cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
            cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
            cs = ctypes.CDLL("/System/Library/Frameworks/ColorSync.framework/ColorSync")
            ax = ctypes.CDLL("/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices")

            # CoreFoundation symbols
            cf.CFRelease.argtypes = [c_void_p]
            cf.CFRelease.restype = None
            cf.CFRetain.argtypes = [c_void_p]
            cf.CFRetain.restype = c_void_p
            cf.CFGetTypeID.argtypes = [c_void_p]
            cf.CFGetTypeID.restype = c_ulong
            cf.CFCopyDescription.argtypes = [c_void_p]
            cf.CFCopyDescription.restype = c_void_p

            cf.CFArrayGetTypeID.argtypes = []
            cf.CFArrayGetTypeID.restype = c_ulong
            cf.CFDictionaryGetTypeID.argtypes = []
            cf.CFDictionaryGetTypeID.restype = c_ulong
            cf.CFStringGetTypeID.argtypes = []
            cf.CFStringGetTypeID.restype = c_ulong
            cf.CFNumberGetTypeID.argtypes = []
            cf.CFNumberGetTypeID.restype = c_ulong
            cf.CFBooleanGetTypeID.argtypes = []
            cf.CFBooleanGetTypeID.restype = c_ulong
            cf.CFUUIDGetTypeID.argtypes = []
            cf.CFUUIDGetTypeID.restype = c_ulong
            cf.CFNullGetTypeID.argtypes = []
            cf.CFNullGetTypeID.restype = c_ulong
            cf.CFDataGetTypeID.argtypes = []
            cf.CFDataGetTypeID.restype = c_ulong

            cf.CFArrayCreate.argtypes = [c_void_p, POINTER(c_void_p), c_long, c_void_p]
            cf.CFArrayCreate.restype = c_void_p
            cf.CFArrayGetCount.argtypes = [c_void_p]
            cf.CFArrayGetCount.restype = c_long
            cf.CFArrayGetValueAtIndex.argtypes = [c_void_p, c_long]
            cf.CFArrayGetValueAtIndex.restype = c_void_p

            cf.CFDictionaryCreate.argtypes = [
                c_void_p,
                POINTER(c_void_p),
                POINTER(c_void_p),
                c_long,
                c_void_p,
                c_void_p,
            ]
            cf.CFDictionaryCreate.restype = c_void_p
            cf.CFDictionaryGetCount.argtypes = [c_void_p]
            cf.CFDictionaryGetCount.restype = c_long
            cf.CFDictionaryGetKeysAndValues.argtypes = [c_void_p, POINTER(c_void_p), POINTER(c_void_p)]
            cf.CFDictionaryGetKeysAndValues.restype = None

            cf.CFStringCreateWithCString.argtypes = [c_void_p, c_char_p, c_uint32]
            cf.CFStringCreateWithCString.restype = c_void_p
            cf.CFStringGetLength.argtypes = [c_void_p]
            cf.CFStringGetLength.restype = c_long
            cf.CFStringGetMaximumSizeForEncoding.argtypes = [c_long, c_uint32]
            cf.CFStringGetMaximumSizeForEncoding.restype = c_long
            cf.CFStringGetCString.argtypes = [c_void_p, c_char_p, c_long, c_uint32]
            cf.CFStringGetCString.restype = c_bool

            cf.CFNumberCreate.argtypes = [c_void_p, c_long, c_void_p]
            cf.CFNumberCreate.restype = c_void_p
            cf.CFNumberIsFloatType.argtypes = [c_void_p]
            cf.CFNumberIsFloatType.restype = c_bool
            cf.CFNumberGetValue.argtypes = [c_void_p, c_long, c_void_p]
            cf.CFNumberGetValue.restype = c_bool

            cf.CFBooleanGetValue.argtypes = [c_void_p]
            cf.CFBooleanGetValue.restype = c_bool

            cf.CFUUIDCreateString.argtypes = [c_void_p, c_void_p]
            cf.CFUUIDCreateString.restype = c_void_p

            cf.CFDataGetLength.argtypes = [c_void_p]
            cf.CFDataGetLength.restype = c_long
            cf.CFDataGetBytePtr.argtypes = [c_void_p]
            cf.CFDataGetBytePtr.restype = POINTER(c_uint8)

            k_array_cb = c_void_p.in_dll(cf, "kCFTypeArrayCallBacks")
            k_dict_key_cb = c_void_p.in_dll(cf, "kCFTypeDictionaryKeyCallBacks")
            k_dict_val_cb = c_void_p.in_dll(cf, "kCFTypeDictionaryValueCallBacks")
            k_bool_true = c_void_p.in_dll(cf, "kCFBooleanTrue")
            k_bool_false = c_void_p.in_dll(cf, "kCFBooleanFalse")
            k_rl_default = c_void_p.in_dll(cf, "kCFRunLoopDefaultMode")

            cf.CFMachPortCreateRunLoopSource.argtypes = [c_void_p, c_void_p, c_long]
            cf.CFMachPortCreateRunLoopSource.restype = c_void_p
            cf.CFMachPortInvalidate.argtypes = [c_void_p]
            cf.CFMachPortInvalidate.restype = None

            cf.CFRunLoopGetCurrent.argtypes = []
            cf.CFRunLoopGetCurrent.restype = c_void_p
            cf.CFRunLoopAddSource.argtypes = [c_void_p, c_void_p, c_void_p]
            cf.CFRunLoopAddSource.restype = None
            cf.CFRunLoopRemoveSource.argtypes = [c_void_p, c_void_p, c_void_p]
            cf.CFRunLoopRemoveSource.restype = None
            cf.CFRunLoopSourceInvalidate.argtypes = [c_void_p]
            cf.CFRunLoopSourceInvalidate.restype = None
            cf.CFRunLoopRunInMode.argtypes = [c_void_p, c_double, c_bool]
            cf.CFRunLoopRunInMode.restype = c_int32
            cf.CFRunLoopStop.argtypes = [c_void_p]
            cf.CFRunLoopStop.restype = None

            # CoreGraphics + ColorSync symbols
            cg.CGGetActiveDisplayList.argtypes = [c_uint32, POINTER(c_uint32), POINTER(c_uint32)]
            cg.CGGetActiveDisplayList.restype = c_int32
            cg.CGDisplayIsBuiltin.argtypes = [c_uint32]
            cg.CGDisplayIsBuiltin.restype = c_uint32
            cg.CGDisplayIsMain.argtypes = [c_uint32]
            cg.CGDisplayIsMain.restype = c_uint32
            cg.CGDisplayIsAsleep.argtypes = [c_uint32]
            cg.CGDisplayIsAsleep.restype = c_uint32
            cg.CGDisplayBounds.argtypes = [c_uint32]
            cg.CGDisplayBounds.restype = CGRect
            cg.CGDisplayVendorNumber.argtypes = [c_uint32]
            cg.CGDisplayVendorNumber.restype = c_uint32
            cg.CGDisplayModelNumber.argtypes = [c_uint32]
            cg.CGDisplayModelNumber.restype = c_uint32
            cg.CGDisplaySerialNumber.argtypes = [c_uint32]
            cg.CGDisplaySerialNumber.restype = c_uint32

            cs.CGDisplayCreateUUIDFromDisplayID.argtypes = [c_uint32]
            cs.CGDisplayCreateUUIDFromDisplayID.restype = c_void_p

            cg.CGWindowListCopyWindowInfo.argtypes = [c_uint32, c_uint32]
            cg.CGWindowListCopyWindowInfo.restype = c_void_p

            cg.CGSessionCopyCurrentDictionary.argtypes = []
            cg.CGSessionCopyCurrentDictionary.restype = c_void_p

            cg.CGEventSourceCreate.argtypes = [c_int32]
            cg.CGEventSourceCreate.restype = c_void_p
            cg.CGEventSourceSecondsSinceLastEventType.argtypes = [c_int32, c_uint32]
            cg.CGEventSourceSecondsSinceLastEventType.restype = c_double
            cg.CGEventSourceKeyState.argtypes = [c_int32, c_uint16]
            cg.CGEventSourceKeyState.restype = c_bool
            cg.CGEventSourceFlagsState.argtypes = [c_int32]
            cg.CGEventSourceFlagsState.restype = c_uint64

            cg.CGEventCreate.argtypes = [c_void_p]
            cg.CGEventCreate.restype = c_void_p
            cg.CGEventGetLocation.argtypes = [c_void_p]
            cg.CGEventGetLocation.restype = CGPoint
            cg.CGEventCreateMouseEvent.argtypes = [c_void_p, c_uint32, CGPoint, c_uint32]
            cg.CGEventCreateMouseEvent.restype = c_void_p
            cg.CGEventCreateKeyboardEvent.argtypes = [c_void_p, c_uint16, c_bool]
            cg.CGEventCreateKeyboardEvent.restype = c_void_p
            cg.CGEventSetIntegerValueField.argtypes = [c_void_p, c_uint32, c_int64]
            cg.CGEventSetIntegerValueField.restype = None
            cg.CGEventGetIntegerValueField.argtypes = [c_void_p, c_uint32]
            cg.CGEventGetIntegerValueField.restype = c_int64
            cg.CGEventSetFlags.argtypes = [c_void_p, c_uint64]
            cg.CGEventSetFlags.restype = None
            cg.CGEventGetFlags.argtypes = [c_void_p]
            cg.CGEventGetFlags.restype = c_uint64
            cg.CGEventPost.argtypes = [c_uint32, c_void_p]
            cg.CGEventPost.restype = None

            cg.CGDisplayRegisterReconfigurationCallback.argtypes = [CGDisplayReconfigurationCallBack, c_void_p]
            cg.CGDisplayRegisterReconfigurationCallback.restype = c_int32
            cg.CGDisplayRemoveReconfigurationCallback.argtypes = [CGDisplayReconfigurationCallBack, c_void_p]
            cg.CGDisplayRemoveReconfigurationCallback.restype = c_int32

            cg.CGEventTapCreate.argtypes = [c_uint32, c_uint32, c_uint32, c_uint64, CGEventTapCallBack, c_void_p]
            cg.CGEventTapCreate.restype = c_void_p
            cg.CGEventTapEnable.argtypes = [c_void_p, c_bool]
            cg.CGEventTapEnable.restype = None

            # ApplicationServices (Accessibility) symbols
            ax.AXIsProcessTrusted.argtypes = []
            ax.AXIsProcessTrusted.restype = c_bool
            ax.AXIsProcessTrustedWithOptions.argtypes = [c_void_p]
            ax.AXIsProcessTrustedWithOptions.restype = c_bool
            k_ax_prompt = c_void_p.in_dll(ax, "kAXTrustedCheckOptionPrompt")

            ax.AXUIElementGetTypeID.argtypes = []
            ax.AXUIElementGetTypeID.restype = c_ulong
            ax.AXValueGetTypeID.argtypes = []
            ax.AXValueGetTypeID.restype = c_ulong
            ax.AXValueGetType.argtypes = [c_void_p]
            ax.AXValueGetType.restype = c_uint32
            ax.AXValueGetValue.argtypes = [c_void_p, c_uint32, c_void_p]
            ax.AXValueGetValue.restype = c_bool

            ax.AXUIElementCreateApplication.argtypes = [c_int32]
            ax.AXUIElementCreateApplication.restype = c_void_p
            ax.AXUIElementCopyAttributeValue.argtypes = [c_void_p, c_void_p, POINTER(c_void_p)]
            ax.AXUIElementCopyAttributeValue.restype = c_int32
            ax.AXUIElementCopyAttributeNames.argtypes = [c_void_p, POINTER(c_void_p)]
            ax.AXUIElementCopyAttributeNames.restype = c_int32

            tid_array = int(cf.CFArrayGetTypeID())
            tid_dict = int(cf.CFDictionaryGetTypeID())
            tid_string = int(cf.CFStringGetTypeID())
            tid_number = int(cf.CFNumberGetTypeID())
            tid_bool = int(cf.CFBooleanGetTypeID())
            tid_uuid = int(cf.CFUUIDGetTypeID())
            tid_null = int(cf.CFNullGetTypeID())
            tid_data = int(cf.CFDataGetTypeID())
            tid_ax_elem = int(ax.AXUIElementGetTypeID())
            tid_ax_val = int(ax.AXValueGetTypeID())
        except (OSError, AttributeError, ValueError) as exc:
            raise MacOSFrameworkUnavailableError(f"macOS system frameworks unavailable: {exc}") from exc

        _cf = cf
        _cg = cg
        _cs = cs
        _ax = ax
        _kCFTypeArrayCallBacks = k_array_cb
        _kCFTypeDictionaryKeyCallBacks = k_dict_key_cb
        _kCFTypeDictionaryValueCallBacks = k_dict_val_cb
        _kCFBooleanTrue = k_bool_true
        _kCFBooleanFalse = k_bool_false
        _kCFRunLoopDefaultMode = k_rl_default
        _kAXTrustedCheckOptionPrompt = k_ax_prompt
        _TID_ARRAY = tid_array
        _TID_DICT = tid_dict
        _TID_STRING = tid_string
        _TID_NUMBER = tid_number
        _TID_BOOL = tid_bool
        _TID_UUID = tid_uuid
        _TID_NULL = tid_null
        _TID_DATA = tid_data
        _TID_AX_ELEMENT = tid_ax_elem
        _TID_AX_VALUE = tid_ax_val
        AXElement._release_fn = cf.CFRelease
        _frameworks_loaded = True


def _ensure_skylight() -> None:
    """Lazily load and bind read-only SkyLight Space inspection symbols."""
    global _skylight_loaded, _sl
    _ensure_frameworks()
    if _skylight_loaded:
        return

    with _framework_lock:
        if _skylight_loaded:
            return
        try:
            sl = ctypes.CDLL("/System/Library/PrivateFrameworks/SkyLight.framework/SkyLight")
        except OSError as exc:
            raise SkyLightUnavailableError(f"SkyLight framework unavailable: {exc}") from exc

        main_conn = getattr(sl, "SLSMainConnectionID", None)
        copy_display_spaces = getattr(sl, "SLSCopyManagedDisplaySpaces", None)
        copy_spaces_for_windows = getattr(sl, "SLSCopySpacesForWindows", None)
        for sym_name, sym in (
            ("SLSMainConnectionID", main_conn),
            ("SLSCopyManagedDisplaySpaces", copy_display_spaces),
            ("SLSCopySpacesForWindows", copy_spaces_for_windows),
        ):
            if sym is None:
                raise SkyLightUnavailableError(f"SkyLight symbol {sym_name} missing")

        main_conn.argtypes = []
        main_conn.restype = c_uint32
        copy_display_spaces.argtypes = [c_uint32]
        copy_display_spaces.restype = c_void_p
        copy_spaces_for_windows.argtypes = [c_uint32, c_int32, c_void_p]
        copy_spaces_for_windows.restype = c_void_p

        _sl = sl
        _skylight_loaded = True


class AXElement:
    """Managed owner for a retained AXUIElementRef."""

    _release_fn: Any = None

    def __init__(self, ref: int, retain: bool = False) -> None:
        _ensure_frameworks()
        if not ref:
            raise ValueError("AXElement cannot wrap a NULL pointer")
        self._release_fn = _cf.CFRelease
        self.ref: int = int(ref)
        if retain:
            _cf.CFRetain(self.ref)

    def release(self) -> None:
        """Release the underlying AXUIElementRef once."""
        if self.ref:
            rel = self._release_fn
            if rel is not None:
                rel(self.ref)
            self.ref = 0

    def __del__(self) -> None:
        self.release()


def cf_release(ref: Any) -> None:
    """Safely release a CoreFoundation pointer or AXElement if non-null."""
    if isinstance(ref, AXElement):
        ref.release()
        return
    ptr = ref.value if isinstance(ref, c_void_p) else ref
    if ptr:
        _ensure_frameworks()
        _cf.CFRelease(ptr)


def _cf_ptr(ref: Any) -> int:
    if isinstance(ref, AXElement):
        return ref.ref
    if isinstance(ref, c_void_p):
        return int(ref.value or 0)
    return int(ref or 0)


def _cf_string_to_py(ref: int) -> str:
    length = _cf.CFStringGetLength(ref)
    if length == 0:
        return ""
    max_bytes = _cf.CFStringGetMaximumSizeForEncoding(length, kCFStringEncodingUTF8)
    buf_size = max(max_bytes + 1, 1)
    buf = ctypes.create_string_buffer(buf_size)
    if _cf.CFStringGetCString(ref, buf, buf_size, kCFStringEncodingUTF8):
        return buf.value.decode("utf-8", errors="replace")
    return ""


def _ax_value_to_py(ref: int) -> dict[str, float] | None:
    val_type = _ax.AXValueGetType(ref)
    if val_type == kAXValueTypeCGPoint:
        pt = CGPoint()
        if _ax.AXValueGetValue(ref, kAXValueTypeCGPoint, byref(pt)):
            return {"x": float(pt.x), "y": float(pt.y)}
    elif val_type == kAXValueTypeCGSize:
        sz = CGSize()
        if _ax.AXValueGetValue(ref, kAXValueTypeCGSize, byref(sz)):
            return {"width": float(sz.width), "height": float(sz.height)}
    elif val_type == kAXValueTypeCGRect:
        rc = CGRect()
        if _ax.AXValueGetValue(ref, kAXValueTypeCGRect, byref(rc)):
            return {
                "x": float(rc.origin.x),
                "y": float(rc.origin.y),
                "width": float(rc.size.width),
                "height": float(rc.size.height),
            }
    return None


def cf_to_py(ref: Any) -> Any:
    """Convert a CFTypeRef recursively into native Python types, retaining nested AXElements."""
    _ensure_frameworks()
    ptr = _cf_ptr(ref)
    if not ptr:
        return None

    tid = _cf.CFGetTypeID(ptr)
    if tid == _TID_NULL:
        return None
    if tid == _TID_BOOL:
        return bool(_cf.CFBooleanGetValue(ptr))
    if tid == _TID_STRING:
        return _cf_string_to_py(ptr)
    if tid == _TID_NUMBER:
        if _cf.CFNumberIsFloatType(ptr):
            val_f = c_double()
            _cf.CFNumberGetValue(ptr, kCFNumberFloat64Type, byref(val_f))
            return float(val_f.value)
        val_i = c_int64()
        _cf.CFNumberGetValue(ptr, kCFNumberSInt64Type, byref(val_i))
        return int(val_i.value)
    if tid == _TID_UUID:
        sref = _cf.CFUUIDCreateString(None, ptr)
        if not sref:
            return None
        try:
            return _cf_string_to_py(sref)
        finally:
            _cf.CFRelease(sref)
    if tid == _TID_DATA:
        length = _cf.CFDataGetLength(ptr)
        if length <= 0:
            return b""
        byte_ptr = _cf.CFDataGetBytePtr(ptr)
        if not byte_ptr:
            return b""
        return ctypes.string_at(byte_ptr, length)
    if tid == _TID_ARRAY:
        count = _cf.CFArrayGetCount(ptr)
        return [cf_to_py(_cf.CFArrayGetValueAtIndex(ptr, idx)) for idx in range(count)]
    if tid == _TID_DICT:
        count = _cf.CFDictionaryGetCount(ptr)
        if count <= 0:
            return {}
        keys = (c_void_p * count)()
        vals = (c_void_p * count)()
        _cf.CFDictionaryGetKeysAndValues(ptr, keys, vals)
        out: dict[Any, Any] = {}
        for idx in range(count):
            k_py = cf_to_py(keys[idx])
            v_py = cf_to_py(vals[idx])
            out[k_py] = v_py
        return out
    if tid == _TID_AX_VALUE:
        return _ax_value_to_py(ptr)
    if tid == _TID_AX_ELEMENT:
        return AXElement(ptr, retain=True)

    desc = _cf.CFCopyDescription(ptr)
    if not desc:
        return None
    try:
        return _cf_string_to_py(desc)
    finally:
        _cf.CFRelease(desc)


def py_str_to_cf(text: str) -> c_void_p:
    """Create a +1 retained CFStringRef from a Python string."""
    _ensure_frameworks()
    ref = _cf.CFStringCreateWithCString(None, text.encode("utf-8"), kCFStringEncodingUTF8)
    if not ref:
        raise MemoryError("CFStringCreateWithCString returned NULL")
    return c_void_p(ref)


def py_int_array_to_cf(values: Iterable[int], *, use_int32: bool = False) -> c_void_p:
    """Create a +1 retained CFArrayRef of CFNumber values."""
    _ensure_frameworks()
    items = list(values)
    num_refs: list[int] = []
    try:
        for item in items:
            if use_int32:
                raw = c_int32(int(item))
                nref = _cf.CFNumberCreate(None, kCFNumberSInt32Type, byref(raw))
            else:
                raw64 = c_int64(int(item))
                nref = _cf.CFNumberCreate(None, kCFNumberSInt64Type, byref(raw64))
            if not nref:
                raise MemoryError("CFNumberCreate returned NULL")
            num_refs.append(nref)

        if num_refs:
            arr_buf = (c_void_p * len(num_refs))(*num_refs)
        else:
            arr_buf = (c_void_p * 1)()
        arr_ref = _cf.CFArrayCreate(
            None, arr_buf, len(num_refs), byref(_kCFTypeArrayCallBacks)
        )
        if not arr_ref:
            raise MemoryError("CFArrayCreate returned NULL")
        return c_void_p(arr_ref)
    finally:
        for nref in num_refs:
            _cf.CFRelease(nref)


def _display_uuid(display_id: int) -> str:
    uuid_ref = _cs.CGDisplayCreateUUIDFromDisplayID(display_id)
    if uuid_ref:
        try:
            uuid_str = cf_to_py(uuid_ref)
            if isinstance(uuid_str, str) and uuid_str:
                return uuid_str.upper()
        finally:
            _cf.CFRelease(uuid_ref)
    vendor = _cg.CGDisplayVendorNumber(display_id)
    model = _cg.CGDisplayModelNumber(display_id)
    serial = _cg.CGDisplaySerialNumber(display_id)
    return f"{vendor:04X}:{model:04X}:{serial:08X}"


def _active_display_ids() -> list[int]:
    _ensure_frameworks()
    count = c_uint32(0)
    err = _cg.CGGetActiveDisplayList(0, None, byref(count))
    if err != 0 or count.value == 0:
        return []
    ids = (c_uint32 * count.value)()
    err = _cg.CGGetActiveDisplayList(count.value, ids, byref(count))
    if err != 0:
        return []
    return [int(ids[idx]) for idx in range(count.value)]


def get_active_displays() -> list[dict[str, Any]]:
    """Return active CoreGraphics displays with UUID, builtin/main flags, and bounds."""
    _ensure_frameworks()
    displays: list[dict[str, Any]] = []
    for did in _active_display_ids():
        rect = _cg.CGDisplayBounds(did)
        displays.append(
            {
                "display_id": did,
                "uuid": _display_uuid(did),
                "is_builtin": bool(_cg.CGDisplayIsBuiltin(did)),
                "is_main": bool(_cg.CGDisplayIsMain(did)),
                "bounds": {
                    "x": float(rect.origin.x),
                    "y": float(rect.origin.y),
                    "width": float(rect.size.width),
                    "height": float(rect.size.height),
                },
            }
        )
    return displays


def _copy_window_list(options: int) -> list[dict[str, Any]] | None:
    _ensure_frameworks()
    ref = _cg.CGWindowListCopyWindowInfo(options, 0)
    if not ref:
        return None
    try:
        result = cf_to_py(ref)
        return result if isinstance(result, list) else None
    finally:
        _cf.CFRelease(ref)


def copy_window_list_all() -> list[dict[str, Any]] | None:
    """Return metadata dicts for non-desktop windows, or None on CG failure (fail-closed)."""
    return _copy_window_list(kCGWindowListOptionAll | kCGWindowListExcludeDesktopElements)


def copy_window_list_on_screen() -> list[dict[str, Any]] | None:
    """Return metadata dicts for on-screen windows, or None on CG failure (fail-closed)."""
    return _copy_window_list(kCGWindowListOptionOnScreenOnly)


def is_screen_locked(*, check_screensaver: bool = True) -> bool:
    """Return True if the macOS GUI session is locked, asleep, off-console, or showing ScreenSaverEngine."""
    _ensure_frameworks()
    ref = _cg.CGSessionCopyCurrentDictionary()
    if not ref:
        return True
    try:
        session = cf_to_py(ref)
        if not isinstance(session, dict):
            return True
        if bool(session.get("CGSSessionScreenIsLocked", False)):
            return True
        if "kCGSSessionOnConsoleKey" in session and not bool(session["kCGSSessionOnConsoleKey"]):
            return True
        if "kCGSessionLoginDoneKey" in session and not bool(session["kCGSessionLoginDoneKey"]):
            return True
    finally:
        _cf.CFRelease(ref)

    active_ids = _active_display_ids()
    if not active_ids or any(_cg.CGDisplayIsAsleep(did) for did in active_ids):
        return True

    if check_screensaver:
        windows = copy_window_list_on_screen()
        if windows is None or any(
            isinstance(win, dict) and win.get("kCGWindowOwnerName") == "ScreenSaverEngine"
            for win in windows
        ):
            return True

    return False


def seconds_since_user_input() -> float:
    """Return seconds elapsed since the last HID input event."""
    _ensure_frameworks()
    return float(
        _cg.CGEventSourceSecondsSinceLastEventType(
            kCGEventSourceStateHIDSystemState, kCGAnyInputEventType
        )
    )


def get_modifier_flags() -> int:
    """Return physical HID modifier flags masked to supported hotkey modifiers."""
    _ensure_frameworks()
    return int(_cg.CGEventSourceFlagsState(kCGEventSourceStateHIDSystemState)) & _RELEVANT_HOTKEY_MODS


def get_cursor_location() -> tuple[float, float]:
    """Return current global cursor position in CoreGraphics coordinates."""
    _ensure_frameworks()
    ev = _cg.CGEventCreate(None)
    if not ev:
        return (0.0, 0.0)
    try:
        pt = _cg.CGEventGetLocation(ev)
        return (float(pt.x), float(pt.y))
    finally:
        _cf.CFRelease(ev)


def is_key_down(keycode: int) -> bool:
    """Return True if the virtual keycode is currently pressed."""
    _ensure_frameworks()
    return bool(_cg.CGEventSourceKeyState(kCGEventSourceStateCombinedSessionState, int(keycode)))


def post_mouse_event(
    event_type: int,
    x: float,
    y: float,
    dx: int = 0,
    dy: int = 0,
    click_state: int = 1,
    button: int = kCGMouseButtonLeft,
    flags: int = 0,
) -> None:
    """Post a synthetic CoreGraphics mouse event from an isolated private event source."""
    _ensure_frameworks()
    src = _cg.CGEventSourceCreate(kCGEventSourceStatePrivate)
    ev = 0
    try:
        ev = _cg.CGEventCreateMouseEvent(
            src or None,
            int(event_type),
            CGPoint(float(x), float(y)),
            int(button),
        )
        if not ev:
            raise RuntimeError(f"CGEventCreateMouseEvent failed for type={event_type}")
        _cg.CGEventSetFlags(ev, int(flags))
        _cg.CGEventSetIntegerValueField(ev, kCGMouseEventClickState, int(click_state))
        if dx:
            _cg.CGEventSetIntegerValueField(ev, kCGMouseEventDeltaX, int(dx))
        if dy:
            _cg.CGEventSetIntegerValueField(ev, kCGMouseEventDeltaY, int(dy))
        _cg.CGEventPost(kCGHIDEventTap, ev)
    finally:
        if ev:
            _cf.CFRelease(ev)
        if src:
            _cf.CFRelease(src)


def post_key_event(keycode: int, key_down: bool, flags: int = 0) -> None:
    """Post a synthetic CoreGraphics keyboard event from an isolated private event source."""
    _ensure_frameworks()
    src = _cg.CGEventSourceCreate(kCGEventSourceStatePrivate)
    ev = 0
    try:
        ev = _cg.CGEventCreateKeyboardEvent(src or None, int(keycode), bool(key_down))
        if not ev:
            raise RuntimeError(f"CGEventCreateKeyboardEvent failed for keycode={keycode}")
        _cg.CGEventSetFlags(ev, int(flags))
        _cg.CGEventPost(kCGHIDEventTap, ev)
    finally:
        if ev:
            _cf.CFRelease(ev)
        if src:
            _cf.CFRelease(src)


def get_managed_display_spaces() -> list[dict[str, Any]]:
    """Return per-display Space descriptors via SkyLight SLSCopyManagedDisplaySpaces."""
    _ensure_skylight()
    cid = _sl.SLSMainConnectionID()
    if not cid:
        raise SkyLightUnavailableError("SLSMainConnectionID returned 0")
    ref = _sl.SLSCopyManagedDisplaySpaces(cid)
    if not ref:
        return []
    try:
        data = cf_to_py(ref)
        return data if isinstance(data, list) else []
    finally:
        _cf.CFRelease(ref)


def get_spaces_for_window(window_id: int) -> list[int] | None:
    """Return Space IDs containing window_id, or None on SkyLight failure (fail-closed)."""
    _ensure_skylight()
    cid = _sl.SLSMainConnectionID()
    if not cid:
        return None
    arr_ref: c_void_p | None = None
    res: Any = None
    try:
        arr_ref = py_int_array_to_cf([int(window_id)], use_int32=True)
        res = _sl.SLSCopySpacesForWindows(cid, kCGSSpaceIncludesAll, arr_ref)
        if not res:
            return None
        data = cf_to_py(res)
        if not isinstance(data, list):
            return None
        return [int(item) for item in data if isinstance(item, int)]
    except Exception as exc:
        print(f"get_spaces_for_window({window_id}) error: {exc}", file=sys.stderr)
        return None
    finally:
        if res:
            _cf.CFRelease(res)
        if arr_ref is not None:
            cf_release(arr_ref)


def is_accessibility_trusted(prompt: bool = False) -> bool:
    """Return True if the current process holds Accessibility (TCC) trust."""
    _ensure_frameworks()
    if not prompt:
        return bool(_ax.AXIsProcessTrusted())

    keys = (c_void_p * 1)(_kAXTrustedCheckOptionPrompt)
    vals = (c_void_p * 1)(_kCFBooleanTrue)
    opts = _cf.CFDictionaryCreate(
        None,
        keys,
        vals,
        1,
        byref(_kCFTypeDictionaryKeyCallBacks),
        byref(_kCFTypeDictionaryValueCallBacks),
    )
    if not opts:
        return bool(_ax.AXIsProcessTrusted())
    try:
        return bool(_ax.AXIsProcessTrustedWithOptions(opts))
    finally:
        _cf.CFRelease(opts)


def ax_create_application(pid: int) -> c_void_p:
    """Create an owned AXUIElementRef for the given process ID."""
    _ensure_frameworks()
    ref = _ax.AXUIElementCreateApplication(int(pid))
    return c_void_p(ref)


def ax_copy_attribute_names(elem: Any) -> list[str]:
    """Return all Accessibility attribute names exposed by elem."""
    _ensure_frameworks()
    ptr = _cf_ptr(elem)
    if not ptr:
        return []
    names_ref = c_void_p()
    err = _ax.AXUIElementCopyAttributeNames(ptr, byref(names_ref))
    if err != kAXErrorSuccess or not names_ref.value:
        return []
    try:
        data = cf_to_py(names_ref.value)
        if isinstance(data, list):
            return [str(x) for x in data]
        return []
    finally:
        _cf.CFRelease(names_ref.value)


def ax_copy_attribute(elem: Any, attr_name: str) -> Any:
    """Copy a single Accessibility attribute from elem, returning native Python types or retained AXElements."""
    _ensure_frameworks()
    ptr = _cf_ptr(elem)
    if not ptr:
        return None
    attr_cf = py_str_to_cf(attr_name)
    val_ref = c_void_p()
    try:
        err = _ax.AXUIElementCopyAttributeValue(ptr, attr_cf, byref(val_ref))
        if err != kAXErrorSuccess or not val_ref.value:
            return None
        try:
            return cf_to_py(val_ref.value)
        finally:
            _cf.CFRelease(val_ref.value)
    finally:
        cf_release(attr_cf)


def _dump_ax_node(elem: Any, depth: int, max_depth: int) -> dict[str, Any]:
    node: dict[str, Any] = {}
    for key, attr in (
        ("role", "AXRole"),
        ("subrole", "AXSubrole"),
        ("identifier", "AXIdentifier"),
        ("title", "AXTitle"),
        ("description", "AXDescription"),
        ("position", "AXPosition"),
        ("size", "AXSize"),
    ):
        val = ax_copy_attribute(elem, attr)
        if val is not None and val != "":
            node[key] = val

    if depth < max_depth:
        children_raw = ax_copy_attribute(elem, "AXChildren")
        if isinstance(children_raw, list) and children_raw:
            children_nodes: list[dict[str, Any]] = []
            try:
                for child in children_raw:
                    if isinstance(child, AXElement):
                        children_nodes.append(_dump_ax_node(child, depth + 1, max_depth))
            finally:
                for child in children_raw:
                    if isinstance(child, AXElement):
                        child.release()
            if children_nodes:
                node["children"] = children_nodes
    return node


def ax_dump_tree(pid: int, max_depth: int = 8) -> list[dict[str, Any]]:
    """Dump the top-level Accessibility tree for pid up to max_depth."""
    _ensure_frameworks()
    app_ref = ax_create_application(pid)
    if not app_ref.value:
        return []
    try:
        root = _dump_ax_node(app_ref, depth=0, max_depth=max_depth)
        return [root] if root else []
    finally:
        cf_release(app_ref)


_MODIFIER_FLAGS: dict[str, int] = {
    "ctrl": kCGEventFlagMaskControl,
    "control": kCGEventFlagMaskControl,
    "opt": kCGEventFlagMaskAlternate,
    "option": kCGEventFlagMaskAlternate,
    "alt": kCGEventFlagMaskAlternate,
    "cmd": kCGEventFlagMaskCommand,
    "command": kCGEventFlagMaskCommand,
    "shift": kCGEventFlagMaskShift,
}

_RELEVANT_HOTKEY_MODS = (
    kCGEventFlagMaskControl
    | kCGEventFlagMaskAlternate
    | kCGEventFlagMaskCommand
    | kCGEventFlagMaskShift
)

_ANSI_KEYCODES: dict[str, int] = {
    "a": 0,
    "s": 1,
    "d": 2,
    "f": 3,
    "h": 4,
    "g": 5,
    "z": 6,
    "x": 7,
    "c": 8,
    "v": 9,
    "b": 11,
    "q": 12,
    "w": 13,
    "e": 14,
    "r": 15,
    "y": 16,
    "t": 17,
    "o": 31,
    "u": 32,
    "i": 34,
    "p": 35,
    "l": 37,
    "j": 38,
    "k": 40,
    "n": 45,
    "m": 46,
}


def parse_hotkey_spec(spec: str) -> tuple[int, int]:
    """Parse a hotkey spec like 'ctrl+opt+cmd+r' into (modifier_mask, macos_keycode)."""
    tokens = [tok.strip().lower() for tok in spec.split("+") if tok.strip()]
    if not tokens:
        raise ValueError(f"Empty hotkey spec: {spec!r}")
    mods = 0
    keycode: int | None = None
    for tok in tokens:
        if tok in _MODIFIER_FLAGS:
            mods |= _MODIFIER_FLAGS[tok]
        elif tok in _ANSI_KEYCODES:
            if keycode is not None:
                raise ValueError(f"Multiple primary keys in hotkey spec: {spec!r}")
            keycode = _ANSI_KEYCODES[tok]
        else:
            raise ValueError(f"Unsupported token {tok!r} in hotkey spec: {spec!r}")
    if keycode is None:
        raise ValueError(f"Hotkey spec missing primary key: {spec!r}")
    return (mods, keycode)


class DisplayReconfigMonitor:
    """Strong-reference wrapper for CGDisplayRegisterReconfigurationCallback."""

    def __init__(self, on_reconfig: Callable[[int, int], None]) -> None:
        _ensure_frameworks()
        self._closed = False
        self._remove_fn = _cg.CGDisplayRemoveReconfigurationCallback

        def _callback(display_id: int, flags: int, _user_info: Any) -> None:
            try:
                on_reconfig(int(display_id), int(flags))
            except Exception as exc:
                print(f"DisplayReconfigMonitor callback error: {exc}", file=sys.stderr)

        self._cb: Any = CGDisplayReconfigurationCallBack(_callback)
        err = _cg.CGDisplayRegisterReconfigurationCallback(self._cb, None)
        if err != 0:
            self._closed = True
            self._cb = None
            raise RuntimeError(f"CGDisplayRegisterReconfigurationCallback failed (err={err})")

    def close(self) -> None:
        """Unregister the display reconfiguration callback cleanly."""
        if self._closed:
            return
        self._closed = True
        cb = self._cb
        self._cb = None
        if cb is not None and self._remove_fn is not None:
            self._remove_fn(cb, None)

    def __del__(self) -> None:
        self.close()


class PassiveHotkeyTap:
    """Passive listen-only CGEventTap attached to the current CFRunLoop."""

    def __init__(
        self,
        bindings: dict[tuple[int, int], Callable[[], None]],
        *,
        on_escape: Callable[[], None] | None = None,
    ) -> None:
        _ensure_frameworks()
        self._bindings = dict(bindings)
        self._on_escape = on_escape
        self._closed = False
        self._mach_port: int = 0
        self._source: int = 0
        self._run_loop: int = 0

        self._enable_fn = _cg.CGEventTapEnable
        self._remove_source_fn = _cf.CFRunLoopRemoveSource
        self._invalidate_source_fn = _cf.CFRunLoopSourceInvalidate
        self._invalidate_port_fn = _cf.CFMachPortInvalidate
        self._release_fn = _cf.CFRelease
        self._default_mode = _kCFRunLoopDefaultMode

        self_ref = weakref.ref(self)
        get_flags_fn = _cg.CGEventGetFlags
        get_int_field_fn = _cg.CGEventGetIntegerValueField

        def _callback(_proxy: Any, event_type: int, event: Any, _user_info: Any) -> Any:
            tap = self_ref()
            if tap is None or tap._closed:
                return event
            try:
                if event_type in (kCGEventTapDisabledByTimeout, kCGEventTapDisabledByUserInput):
                    if tap._mach_port:
                        tap._enable_fn(tap._mach_port, True)
                    return event
                if event_type == kCGEventKeyDown and event:
                    if int(get_int_field_fn(event, kCGKeyboardEventAutorepeat)) != 0:
                        return event
                    keycode = int(get_int_field_fn(event, kCGKeyboardEventKeycode))
                    if keycode == KEY_ESCAPE and tap._on_escape is not None:
                        tap._on_escape()
                    flags = int(get_flags_fn(event)) & _RELEVANT_HOTKEY_MODS
                    handler = tap._bindings.get((flags, keycode))
                    if handler is not None:
                        handler()
            except Exception as exc:
                print(f"PassiveHotkeyTap callback error: {exc}", file=sys.stderr)
            return event

        self._cb: Any = CGEventTapCallBack(_callback)
        port = _cg.CGEventTapCreate(
            kCGSessionEventTap,
            kCGHeadInsertEventTap,
            kCGEventTapOptionListenOnly,
            1 << kCGEventKeyDown,
            self._cb,
            None,
        )
        if not port:
            self._closed = True
            self._cb = None
            raise PermissionError(
                "CGEventTapCreate returned NULL (Accessibility or Input Monitoring trust required)"
            )
        self._mach_port = int(port)
        source = _cf.CFMachPortCreateRunLoopSource(None, self._mach_port, 0)
        if not source:
            self._invalidate_port_fn(self._mach_port)
            self._release_fn(self._mach_port)
            self._mach_port = 0
            self._closed = True
            self._cb = None
            raise RuntimeError("CFMachPortCreateRunLoopSource returned NULL")

        self._source = int(source)
        rl = _cf.CFRunLoopGetCurrent()
        if rl:
            _cf.CFRetain(rl)
            self._run_loop = int(rl)
            _cf.CFRunLoopAddSource(self._run_loop, self._source, self._default_mode)
        self._enable_fn(self._mach_port, True)

    def close(self) -> None:
        """Disable, detach, and release the CGEventTap and CFRunLoopSource."""
        if self._closed:
            return
        self._closed = True
        if self._mach_port and self._enable_fn is not None:
            self._enable_fn(self._mach_port, False)
        if self._source:
            if self._run_loop and self._remove_source_fn is not None:
                self._remove_source_fn(self._run_loop, self._source, self._default_mode)
            if self._invalidate_source_fn is not None:
                self._invalidate_source_fn(self._source)
            if self._release_fn is not None:
                self._release_fn(self._source)
            self._source = 0
        if self._run_loop:
            if self._release_fn is not None:
                self._release_fn(self._run_loop)
            self._run_loop = 0
        if self._mach_port:
            if self._invalidate_port_fn is not None:
                self._invalidate_port_fn(self._mach_port)
            if self._release_fn is not None:
                self._release_fn(self._mach_port)
            self._mach_port = 0
        self._cb = None

    def __del__(self) -> None:
        self.close()


def run_loop_tick(seconds: float = 1.0) -> int:
    """Run the current thread's CFRunLoop in default mode for up to seconds."""
    _ensure_frameworks()
    return int(_cf.CFRunLoopRunInMode(_kCFRunLoopDefaultMode, float(seconds), False))


def get_current_run_loop() -> int:
    """Return a retained CFRunLoopRef pointer for the current thread, or 0."""
    _ensure_frameworks()
    rl = _cf.CFRunLoopGetCurrent()
    if not rl:
        return 0
    _cf.CFRetain(rl)
    return int(rl)


def stop_run_loop(run_loop_ref: int) -> None:
    """Stop a previously captured CFRunLoopRef if non-zero."""
    if not run_loop_ref:
        return
    _ensure_frameworks()
    _cf.CFRunLoopStop(int(run_loop_ref))


def stop_current_run_loop() -> None:
    """Stop the current thread's CFRunLoop if active."""
    _ensure_frameworks()
    rl = _cf.CFRunLoopGetCurrent()
    if rl:
        _cf.CFRunLoopStop(rl)
