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
from typing import Any, Callable, Iterable

# CoreFoundation / CoreGraphics constants
kCFStringEncodingUTF8 = 0x08000100
kCFNumberSInt32Type = 3
kCFNumberSInt64Type = 4
kCFNumberFloat64Type = 6

kCGWindowListOptionAll = 0
kCGWindowListExcludeDesktopElements = 16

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

kCGKeyboardEventKeycode = 9

kCGMouseEventClickState = 1
kCGMouseEventDeltaX = 4
kCGMouseEventDeltaY = 5

kAXErrorSuccess = 0
kAXValueTypeCGPoint = 1
kAXValueTypeCGSize = 2
kAXValueTypeCGRect = 3

# SkyLight selector mask: includes user + current + other Spaces
kCGSSpaceIncludesAll = 7


class CGPoint(Structure):
    """2D CoreGraphics point."""

    _fields_ = [("x", c_double), ("y", c_double)]


class CGSize(Structure):
    """2D CoreGraphics size."""

    _fields_ = [("width", c_double), ("height", c_double)]


class CGRect(Structure):
    """CoreGraphics rectangle with top-left origin."""

    _fields_ = [("origin", CGPoint), ("size", CGSize)]


# Load system frameworks
_cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
_cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
_cs = ctypes.CDLL("/System/Library/Frameworks/ColorSync.framework/ColorSync")
_ax = ctypes.CDLL("/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices")
_sl = ctypes.CDLL("/System/Library/PrivateFrameworks/SkyLight.framework/SkyLight")

# CoreFoundation symbols
_cf.CFRelease.argtypes = [c_void_p]
_cf.CFRelease.restype = None
_cf.CFRetain.argtypes = [c_void_p]
_cf.CFRetain.restype = c_void_p
_cf.CFGetTypeID.argtypes = [c_void_p]
_cf.CFGetTypeID.restype = c_ulong
_cf.CFCopyDescription.argtypes = [c_void_p]
_cf.CFCopyDescription.restype = c_void_p

_cf.CFArrayGetTypeID.argtypes = []
_cf.CFArrayGetTypeID.restype = c_ulong
_cf.CFDictionaryGetTypeID.argtypes = []
_cf.CFDictionaryGetTypeID.restype = c_ulong
_cf.CFStringGetTypeID.argtypes = []
_cf.CFStringGetTypeID.restype = c_ulong
_cf.CFNumberGetTypeID.argtypes = []
_cf.CFNumberGetTypeID.restype = c_ulong
_cf.CFBooleanGetTypeID.argtypes = []
_cf.CFBooleanGetTypeID.restype = c_ulong
_cf.CFUUIDGetTypeID.argtypes = []
_cf.CFUUIDGetTypeID.restype = c_ulong
_cf.CFNullGetTypeID.argtypes = []
_cf.CFNullGetTypeID.restype = c_ulong
_cf.CFDataGetTypeID.argtypes = []
_cf.CFDataGetTypeID.restype = c_ulong

_cf.CFArrayCreate.argtypes = [c_void_p, POINTER(c_void_p), c_long, c_void_p]
_cf.CFArrayCreate.restype = c_void_p
_cf.CFArrayGetCount.argtypes = [c_void_p]
_cf.CFArrayGetCount.restype = c_long
_cf.CFArrayGetValueAtIndex.argtypes = [c_void_p, c_long]
_cf.CFArrayGetValueAtIndex.restype = c_void_p

_cf.CFDictionaryCreate.argtypes = [
    c_void_p,
    POINTER(c_void_p),
    POINTER(c_void_p),
    c_long,
    c_void_p,
    c_void_p,
]
_cf.CFDictionaryCreate.restype = c_void_p
_cf.CFDictionaryGetCount.argtypes = [c_void_p]
_cf.CFDictionaryGetCount.restype = c_long
_cf.CFDictionaryGetKeysAndValues.argtypes = [c_void_p, POINTER(c_void_p), POINTER(c_void_p)]
_cf.CFDictionaryGetKeysAndValues.restype = None

_cf.CFStringCreateWithCString.argtypes = [c_void_p, c_char_p, c_uint32]
_cf.CFStringCreateWithCString.restype = c_void_p
_cf.CFStringGetLength.argtypes = [c_void_p]
_cf.CFStringGetLength.restype = c_long
_cf.CFStringGetMaximumSizeForEncoding.argtypes = [c_long, c_uint32]
_cf.CFStringGetMaximumSizeForEncoding.restype = c_long
_cf.CFStringGetCString.argtypes = [c_void_p, c_char_p, c_long, c_uint32]
_cf.CFStringGetCString.restype = c_bool

_cf.CFNumberCreate.argtypes = [c_void_p, c_long, c_void_p]
_cf.CFNumberCreate.restype = c_void_p
_cf.CFNumberIsFloatType.argtypes = [c_void_p]
_cf.CFNumberIsFloatType.restype = c_bool
_cf.CFNumberGetValue.argtypes = [c_void_p, c_long, c_void_p]
_cf.CFNumberGetValue.restype = c_bool

_cf.CFBooleanGetValue.argtypes = [c_void_p]
_cf.CFBooleanGetValue.restype = c_bool

_cf.CFUUIDCreateString.argtypes = [c_void_p, c_void_p]
_cf.CFUUIDCreateString.restype = c_void_p

_cf.CFDataGetLength.argtypes = [c_void_p]
_cf.CFDataGetLength.restype = c_long
_cf.CFDataGetBytePtr.argtypes = [c_void_p]
_cf.CFDataGetBytePtr.restype = POINTER(c_uint8)

_kCFTypeArrayCallBacks = c_void_p.in_dll(_cf, "kCFTypeArrayCallBacks")
_kCFTypeDictionaryKeyCallBacks = c_void_p.in_dll(_cf, "kCFTypeDictionaryKeyCallBacks")
_kCFTypeDictionaryValueCallBacks = c_void_p.in_dll(_cf, "kCFTypeDictionaryValueCallBacks")
_kCFBooleanTrue = c_void_p.in_dll(_cf, "kCFBooleanTrue")
_kCFBooleanFalse = c_void_p.in_dll(_cf, "kCFBooleanFalse")
_kCFRunLoopDefaultMode = c_void_p.in_dll(_cf, "kCFRunLoopDefaultMode")

_cf.CFMachPortCreateRunLoopSource.argtypes = [c_void_p, c_void_p, c_long]
_cf.CFMachPortCreateRunLoopSource.restype = c_void_p
_cf.CFMachPortInvalidate.argtypes = [c_void_p]
_cf.CFMachPortInvalidate.restype = None

_cf.CFRunLoopGetCurrent.argtypes = []
_cf.CFRunLoopGetCurrent.restype = c_void_p
_cf.CFRunLoopAddSource.argtypes = [c_void_p, c_void_p, c_void_p]
_cf.CFRunLoopAddSource.restype = None
_cf.CFRunLoopRemoveSource.argtypes = [c_void_p, c_void_p, c_void_p]
_cf.CFRunLoopRemoveSource.restype = None
_cf.CFRunLoopSourceInvalidate.argtypes = [c_void_p]
_cf.CFRunLoopSourceInvalidate.restype = None
_cf.CFRunLoopRunInMode.argtypes = [c_void_p, c_double, c_bool]
_cf.CFRunLoopRunInMode.restype = c_int32
_cf.CFRunLoopStop.argtypes = [c_void_p]
_cf.CFRunLoopStop.restype = None

# CoreGraphics + ColorSync symbols
_cg.CGGetActiveDisplayList.argtypes = [c_uint32, POINTER(c_uint32), POINTER(c_uint32)]
_cg.CGGetActiveDisplayList.restype = c_int32
_cg.CGDisplayIsBuiltin.argtypes = [c_uint32]
_cg.CGDisplayIsBuiltin.restype = c_uint32
_cg.CGDisplayIsMain.argtypes = [c_uint32]
_cg.CGDisplayIsMain.restype = c_uint32
_cg.CGDisplayBounds.argtypes = [c_uint32]
_cg.CGDisplayBounds.restype = CGRect
_cg.CGDisplayVendorNumber.argtypes = [c_uint32]
_cg.CGDisplayVendorNumber.restype = c_uint32
_cg.CGDisplayModelNumber.argtypes = [c_uint32]
_cg.CGDisplayModelNumber.restype = c_uint32
_cg.CGDisplaySerialNumber.argtypes = [c_uint32]
_cg.CGDisplaySerialNumber.restype = c_uint32

_cs.CGDisplayCreateUUIDFromDisplayID.argtypes = [c_uint32]
_cs.CGDisplayCreateUUIDFromDisplayID.restype = c_void_p

_cg.CGWindowListCopyWindowInfo.argtypes = [c_uint32, c_uint32]
_cg.CGWindowListCopyWindowInfo.restype = c_void_p

_cg.CGSessionCopyCurrentDictionary.argtypes = []
_cg.CGSessionCopyCurrentDictionary.restype = c_void_p

_cg.CGEventSourceSecondsSinceLastEventType.argtypes = [c_int32, c_uint32]
_cg.CGEventSourceSecondsSinceLastEventType.restype = c_double
_cg.CGEventSourceKeyState.argtypes = [c_int32, c_uint16]
_cg.CGEventSourceKeyState.restype = c_bool

_cg.CGEventCreate.argtypes = [c_void_p]
_cg.CGEventCreate.restype = c_void_p
_cg.CGEventGetLocation.argtypes = [c_void_p]
_cg.CGEventGetLocation.restype = CGPoint
_cg.CGEventCreateMouseEvent.argtypes = [c_void_p, c_uint32, CGPoint, c_uint32]
_cg.CGEventCreateMouseEvent.restype = c_void_p
_cg.CGEventCreateKeyboardEvent.argtypes = [c_void_p, c_uint16, c_bool]
_cg.CGEventCreateKeyboardEvent.restype = c_void_p
_cg.CGEventSetIntegerValueField.argtypes = [c_void_p, c_uint32, c_int64]
_cg.CGEventSetIntegerValueField.restype = None
_cg.CGEventGetIntegerValueField.argtypes = [c_void_p, c_uint32]
_cg.CGEventGetIntegerValueField.restype = c_int64
_cg.CGEventSetFlags.argtypes = [c_void_p, c_uint64]
_cg.CGEventSetFlags.restype = None
_cg.CGEventGetFlags.argtypes = [c_void_p]
_cg.CGEventGetFlags.restype = c_uint64
_cg.CGEventPost.argtypes = [c_uint32, c_void_p]
_cg.CGEventPost.restype = None

CGDisplayReconfigurationCallBack = ctypes.CFUNCTYPE(None, c_uint32, c_uint32, c_void_p)
_cg.CGDisplayRegisterReconfigurationCallback.argtypes = [CGDisplayReconfigurationCallBack, c_void_p]
_cg.CGDisplayRegisterReconfigurationCallback.restype = c_int32
_cg.CGDisplayRemoveReconfigurationCallback.argtypes = [CGDisplayReconfigurationCallBack, c_void_p]
_cg.CGDisplayRemoveReconfigurationCallback.restype = c_int32

CGEventTapCallBack = ctypes.CFUNCTYPE(c_void_p, c_void_p, c_uint32, c_void_p, c_void_p)
_cg.CGEventTapCreate.argtypes = [c_uint32, c_uint32, c_uint32, c_uint64, CGEventTapCallBack, c_void_p]
_cg.CGEventTapCreate.restype = c_void_p
_cg.CGEventTapEnable.argtypes = [c_void_p, c_bool]
_cg.CGEventTapEnable.restype = None

# SkyLight symbols
_sl.SLSMainConnectionID.argtypes = []
_sl.SLSMainConnectionID.restype = c_uint32
_sl.SLSCopyManagedDisplaySpaces.argtypes = [c_uint32]
_sl.SLSCopyManagedDisplaySpaces.restype = c_void_p
_sl.SLSCopySpacesForWindows.argtypes = [c_uint32, c_int32, c_void_p]
_sl.SLSCopySpacesForWindows.restype = c_void_p

# ApplicationServices (Accessibility) symbols
_ax.AXIsProcessTrusted.argtypes = []
_ax.AXIsProcessTrusted.restype = c_bool
_ax.AXIsProcessTrustedWithOptions.argtypes = [c_void_p]
_ax.AXIsProcessTrustedWithOptions.restype = c_bool
_kAXTrustedCheckOptionPrompt = c_void_p.in_dll(_ax, "kAXTrustedCheckOptionPrompt")

_ax.AXUIElementGetTypeID.argtypes = []
_ax.AXUIElementGetTypeID.restype = c_ulong
_ax.AXValueGetTypeID.argtypes = []
_ax.AXValueGetTypeID.restype = c_ulong
_ax.AXValueGetType.argtypes = [c_void_p]
_ax.AXValueGetType.restype = c_uint32
_ax.AXValueGetValue.argtypes = [c_void_p, c_uint32, c_void_p]
_ax.AXValueGetValue.restype = c_bool

_ax.AXUIElementCreateApplication.argtypes = [c_int32]
_ax.AXUIElementCreateApplication.restype = c_void_p
_ax.AXUIElementCopyAttributeValue.argtypes = [c_void_p, c_void_p, POINTER(c_void_p)]
_ax.AXUIElementCopyAttributeValue.restype = c_int32
_ax.AXUIElementCopyAttributeNames.argtypes = [c_void_p, POINTER(c_void_p)]
_ax.AXUIElementCopyAttributeNames.restype = c_int32

# Cached CFTypeIDs
_TID_ARRAY = _cf.CFArrayGetTypeID()
_TID_DICT = _cf.CFDictionaryGetTypeID()
_TID_STRING = _cf.CFStringGetTypeID()
_TID_NUMBER = _cf.CFNumberGetTypeID()
_TID_BOOL = _cf.CFBooleanGetTypeID()
_TID_UUID = _cf.CFUUIDGetTypeID()
_TID_NULL = _cf.CFNullGetTypeID()
_TID_DATA = _cf.CFDataGetTypeID()
_TID_AX_ELEMENT = _ax.AXUIElementGetTypeID()
_TID_AX_VALUE = _ax.AXValueGetTypeID()


class AXElement:
    """Managed owner for a retained AXUIElementRef."""

    _release_fn = _cf.CFRelease

    def __init__(self, ref: int, retain: bool = False) -> None:
        if not ref:
            raise ValueError("AXElement cannot wrap a NULL pointer")
        self.ref: int = int(ref)
        if retain:
            _cf.CFRetain(self.ref)

    def release(self) -> None:
        """Release the underlying AXUIElementRef once."""
        if self.ref:
            self._release_fn(self.ref)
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


def cf_to_py(ref: Any, *, retain_ax_elements: bool = False) -> Any:
    """Convert a CFTypeRef recursively into native Python types without consuming ref."""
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
        return ctypes.string_at(byte_ptr, length)
    if tid == _TID_ARRAY:
        count = _cf.CFArrayGetCount(ptr)
        return [
            cf_to_py(_cf.CFArrayGetValueAtIndex(ptr, idx), retain_ax_elements=retain_ax_elements)
            for idx in range(count)
        ]
    if tid == _TID_DICT:
        count = _cf.CFDictionaryGetCount(ptr)
        if count <= 0:
            return {}
        keys = (c_void_p * count)()
        vals = (c_void_p * count)()
        _cf.CFDictionaryGetKeysAndValues(ptr, keys, vals)
        out: dict[Any, Any] = {}
        for idx in range(count):
            k_py = cf_to_py(keys[idx], retain_ax_elements=retain_ax_elements)
            v_py = cf_to_py(vals[idx], retain_ax_elements=retain_ax_elements)
            out[k_py] = v_py
        return out
    if tid == _TID_AX_VALUE:
        return _ax_value_to_py(ptr)
    if tid == _TID_AX_ELEMENT:
        return AXElement(ptr, retain=retain_ax_elements)

    desc = _cf.CFCopyDescription(ptr)
    if not desc:
        return None
    try:
        return _cf_string_to_py(desc)
    finally:
        _cf.CFRelease(desc)


def py_str_to_cf(text: str) -> c_void_p:
    """Create a +1 retained CFStringRef from a Python string."""
    ref = _cf.CFStringCreateWithCString(None, text.encode("utf-8"), kCFStringEncodingUTF8)
    if not ref:
        raise MemoryError("CFStringCreateWithCString returned NULL")
    return c_void_p(ref)


def py_int_array_to_cf(values: Iterable[int], *, use_int32: bool = False) -> c_void_p:
    """Create a +1 retained CFArrayRef of CFNumber values."""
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


def get_active_displays() -> list[dict[str, Any]]:
    """Return active CoreGraphics displays with UUID, builtin/main flags, and bounds."""
    count = c_uint32(0)
    err = _cg.CGGetActiveDisplayList(0, None, byref(count))
    if err != 0 or count.value == 0:
        return []
    ids = (c_uint32 * count.value)()
    err = _cg.CGGetActiveDisplayList(count.value, ids, byref(count))
    if err != 0:
        return []

    displays: list[dict[str, Any]] = []
    for idx in range(count.value):
        did = int(ids[idx])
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


def copy_window_list_all() -> list[dict[str, Any]]:
    """Return metadata dicts for all non-desktop windows via CGWindowListCopyWindowInfo."""
    ref = _cg.CGWindowListCopyWindowInfo(
        kCGWindowListOptionAll | kCGWindowListExcludeDesktopElements, 0
    )
    if not ref:
        return []
    try:
        result = cf_to_py(ref)
        return result if isinstance(result, list) else []
    finally:
        _cf.CFRelease(ref)


def is_screen_locked() -> bool:
    """Return True if the active macOS GUI session screen is locked."""
    ref = _cg.CGSessionCopyCurrentDictionary()
    if not ref:
        return False
    try:
        session = cf_to_py(ref)
        if isinstance(session, dict):
            return bool(session.get("CGSSessionScreenIsLocked", False))
        return False
    finally:
        _cf.CFRelease(ref)


def seconds_since_user_input() -> float:
    """Return seconds elapsed since the last HID input event."""
    return float(
        _cg.CGEventSourceSecondsSinceLastEventType(
            kCGEventSourceStateHIDSystemState, kCGAnyInputEventType
        )
    )


def get_cursor_location() -> tuple[float, float]:
    """Return current global cursor position in CoreGraphics coordinates."""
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
    return bool(_cg.CGEventSourceKeyState(kCGEventSourceStateCombinedSessionState, int(keycode)))


def post_mouse_event(
    event_type: int,
    x: float,
    y: float,
    dx: int = 0,
    dy: int = 0,
    click_state: int = 1,
    button: int = kCGMouseButtonLeft,
) -> None:
    """Post a synthetic CoreGraphics mouse event at global coordinates (x, y)."""
    ev = _cg.CGEventCreateMouseEvent(None, int(event_type), CGPoint(float(x), float(y)), int(button))
    if not ev:
        raise RuntimeError(f"CGEventCreateMouseEvent failed for type={event_type}")
    try:
        _cg.CGEventSetIntegerValueField(ev, kCGMouseEventClickState, int(click_state))
        if dx:
            _cg.CGEventSetIntegerValueField(ev, kCGMouseEventDeltaX, int(dx))
        if dy:
            _cg.CGEventSetIntegerValueField(ev, kCGMouseEventDeltaY, int(dy))
        _cg.CGEventPost(kCGHIDEventTap, ev)
    finally:
        _cf.CFRelease(ev)


def post_key_event(keycode: int, key_down: bool, flags: int = 0) -> None:
    """Post a synthetic CoreGraphics keyboard event."""
    ev = _cg.CGEventCreateKeyboardEvent(None, int(keycode), bool(key_down))
    if not ev:
        raise RuntimeError(f"CGEventCreateKeyboardEvent failed for keycode={keycode}")
    try:
        if flags:
            _cg.CGEventSetFlags(ev, int(flags))
        _cg.CGEventPost(kCGHIDEventTap, ev)
    finally:
        _cf.CFRelease(ev)


def get_managed_display_spaces() -> list[dict[str, Any]]:
    """Return per-display Space descriptors via SkyLight SLSCopyManagedDisplaySpaces."""
    cid = _sl.SLSMainConnectionID()
    ref = _sl.SLSCopyManagedDisplaySpaces(cid)
    if not ref:
        return []
    try:
        data = cf_to_py(ref)
        return data if isinstance(data, list) else []
    finally:
        _cf.CFRelease(ref)


def get_spaces_for_window(window_id: int) -> list[int]:
    """Return Space IDs containing window_id via SkyLight SLSCopySpacesForWindows."""
    cid = _sl.SLSMainConnectionID()
    try:
        arr_ref = py_int_array_to_cf([int(window_id)], use_int32=True)
    except Exception:
        return []
    res = None
    try:
        res = _sl.SLSCopySpacesForWindows(cid, kCGSSpaceIncludesAll, arr_ref)
        if not res:
            return []
        data = cf_to_py(res)
        if not isinstance(data, list):
            return []
        return [int(item) for item in data if isinstance(item, int)]
    except Exception:
        return []
    finally:
        if res:
            _cf.CFRelease(res)
        cf_release(arr_ref)


def is_accessibility_trusted(prompt: bool = False) -> bool:
    """Return True if the current process holds Accessibility (TCC) trust."""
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
    ref = _ax.AXUIElementCreateApplication(int(pid))
    return c_void_p(ref)


def ax_copy_attribute_names(elem: Any) -> list[str]:
    """Return all Accessibility attribute names exposed by elem."""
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
            # Retain nested AXUIElementRefs so children remain valid after val_ref is released.
            return cf_to_py(val_ref.value, retain_ax_elements=True)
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

    _remove_fn = _cg.CGDisplayRemoveReconfigurationCallback

    def __init__(self, on_reconfig: Callable[[int, int], None]) -> None:
        self._closed = False

        def _callback(display_id: int, flags: int, _user_info: Any) -> None:
            try:
                on_reconfig(int(display_id), int(flags))
            except Exception:
                pass

        self._cb = CGDisplayReconfigurationCallBack(_callback)
        err = _cg.CGDisplayRegisterReconfigurationCallback(self._cb, None)
        if err != 0:
            self._closed = True
            raise RuntimeError(f"CGDisplayRegisterReconfigurationCallback failed (err={err})")

    def close(self) -> None:
        """Unregister the display reconfiguration callback cleanly."""
        if self._closed:
            return
        self._closed = True
        try:
            self._remove_fn(self._cb, None)
        finally:
            self._cb = None

    def __del__(self) -> None:
        self.close()


class PassiveHotkeyTap:
    """Passive listen-only CGEventTap attached to the current CFRunLoop."""

    _enable_fn = _cg.CGEventTapEnable
    _remove_source_fn = _cf.CFRunLoopRemoveSource
    _invalidate_source_fn = _cf.CFRunLoopSourceInvalidate
    _invalidate_port_fn = _cf.CFMachPortInvalidate
    _release_fn = _cf.CFRelease

    def __init__(self, bindings: dict[tuple[int, int], Callable[[], None]]) -> None:
        self._bindings = dict(bindings)
        self._closed = False
        self._mach_port: int = 0
        self._source: int = 0
        self._run_loop: int = 0

        def _callback(_proxy: Any, event_type: int, event: Any, _user_info: Any) -> Any:
            try:
                if event_type in (kCGEventTapDisabledByTimeout, kCGEventTapDisabledByUserInput):
                    if self._mach_port:
                        self._enable_fn(self._mach_port, True)
                    return event
                if event_type == kCGEventKeyDown and event:
                    flags = int(_cg.CGEventGetFlags(event)) & _RELEVANT_HOTKEY_MODS
                    keycode = int(_cg.CGEventGetIntegerValueField(event, kCGKeyboardEventKeycode))
                    handler = self._bindings.get((flags, keycode))
                    if handler is not None:
                        handler()
            except Exception:
                pass
            return event

        self._cb = CGEventTapCallBack(_callback)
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
        self._run_loop = int(_cf.CFRunLoopGetCurrent() or 0)
        if self._run_loop:
            _cf.CFRunLoopAddSource(self._run_loop, self._source, _kCFRunLoopDefaultMode)
        self._enable_fn(self._mach_port, True)

    def close(self) -> None:
        """Disable, detach, and release the CGEventTap and CFRunLoopSource."""
        if self._closed:
            return
        self._closed = True
        if self._mach_port:
            self._enable_fn(self._mach_port, False)
        if self._source:
            if self._run_loop:
                self._remove_source_fn(self._run_loop, self._source, _kCFRunLoopDefaultMode)
            self._invalidate_source_fn(self._source)
            self._release_fn(self._source)
            self._source = 0
        if self._mach_port:
            self._invalidate_port_fn(self._mach_port)
            self._release_fn(self._mach_port)
            self._mach_port = 0
        self._cb = None

    def __del__(self) -> None:
        self.close()


def run_loop_tick(seconds: float = 1.0) -> int:
    """Run the current thread's CFRunLoop in default mode for up to seconds."""
    return int(_cf.CFRunLoopRunInMode(_kCFRunLoopDefaultMode, float(seconds), False))


def stop_current_run_loop() -> None:
    """Stop the current thread's CFRunLoop if active."""
    rl = _cf.CFRunLoopGetCurrent()
    if rl:
        _cf.CFRunLoopStop(rl)
