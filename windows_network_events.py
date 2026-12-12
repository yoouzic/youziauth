# Copyright (C) 2026 yoouzic
# SPDX-License-Identifier: GPL-3.0-only

"""Optional Windows wake-ups for the existing network check loop."""

import ctypes as ct
from contextlib import ExitStack, contextmanager


_load = getattr(ct, "WinDLL", None)
_callback = getattr(ct, "WINFUNCTYPE", ct.CFUNCTYPE)
_DWORD = ct.c_uint32
_HANDLE = ct.c_void_p
_PHANDLE = ct.POINTER(_HANDLE)
_ACM = 0x08
_CONNECTION_COMPLETE = 10
# WLAN_CONNECTION_NOTIFICATION_DATA up to wlanReasonCode. Skip the mode,
# profile name, DOT11_SSID, BSS type and security flag without reading them.
_REASON_OFFSET = 4 + 256 * 2 + 36 + 4 + 4
# NL_NETWORK_CONNECTIVITY_LEVEL_HINT: None < Local < Constrained < Internet.
_RANK = {1: 0, 2: 1, 4: 2, 3: 3}
_uncancelled = []


class _Hint(ct.Structure):
    _fields_ = [("level", ct.c_int), ("cost", ct.c_int), ("flags", ct.c_ubyte * 3)]


class _Notification(ct.Structure):
    _fields_ = [
        ("source", _DWORD), ("code", _DWORD), ("_interface", ct.c_ubyte * 16),
        ("size", _DWORD), ("data", ct.c_void_p),
    ]


_HintCallback = _callback(None, ct.c_void_p, _Hint)  # passed by value
_AddressCallback = _callback(None, ct.c_void_p, ct.c_void_p, ct.c_int)
_WlanCallback = _callback(None, ct.POINTER(_Notification), ct.c_void_p)


def _function(dll, name, *types):
    function = getattr(dll, name)
    function.argtypes = types
    function.restype = _DWORD
    return function


def _cancel(callback, close, *args):
    # Keep the ctypes function pointer alive until Windows confirms removal.
    try:
        if close(*args) == 0:
            return
    except Exception:
        pass
    _uncancelled.append(callback)


def _watch_ip(stack, signal):
    dll = _load("iphlpapi.dll")
    cancel = _function(dll, "CancelMibChangeNotify2", _HANDLE)
    handle = _HANDLE()
    rank = None

    @_HintCallback
    def connectivity(_context, hint):
        nonlocal rank
        level = _RANK.get(hint.level)
        if level is None:
            return  # An unknown/hidden hint can arrive between disconnect and recovery.
        previous, rank = rank, level
        if previous is not None and rank > previous:
            signal()

    try:
        register = _function(dll, "NotifyNetworkConnectivityHintChange",
                             _HintCallback, ct.c_void_p, ct.c_ubyte, _PHANDLE)
        if register(connectivity, None, True, ct.byref(handle)) == 0:
            stack.callback(_cancel, connectivity, cancel, handle)
            return
    except (AttributeError, OSError):
        pass  # Connectivity hints require Windows 10 version 2004 or later.

    @_AddressCallback
    def address(_context, _row, change):
        if change == 1:  # MibAddInstance only; ignore parameter changes and removals.
            signal()

    register = _function(dll, "NotifyUnicastIpAddressChange", ct.c_ushort,
                         _AddressCallback, ct.c_void_p, ct.c_ubyte, _PHANDLE)
    if register(2, address, None, False, ct.byref(handle)) == 0:  # AF_INET
        stack.callback(_cancel, address, cancel, handle)


def _watch_wifi(stack, signal):
    dll = _load("wlanapi.dll")
    open_handle = _function(dll, "WlanOpenHandle", _DWORD, ct.c_void_p,
                            ct.POINTER(_DWORD), _PHANDLE)
    close = _function(dll, "WlanCloseHandle", _HANDLE, ct.c_void_p)
    register = _function(dll, "WlanRegisterNotification", _HANDLE, _DWORD, ct.c_int,
                         _WlanCallback, ct.c_void_p, ct.c_void_p, ct.POINTER(_DWORD))

    @_WlanCallback
    def connected(pointer, _context):
        if not pointer:
            return
        event = pointer.contents
        if (event.source == _ACM and event.code == _CONNECTION_COMPLETE
                and event.data and event.size >= _REASON_OFFSET + ct.sizeof(_DWORD)
                and _DWORD.from_address(event.data + _REASON_OFFSET).value == 0):
            signal()

    handle = _HANDLE()
    if open_handle(2, None, ct.byref(_DWORD()), ct.byref(handle)) != 0:
        return
    # Closing the client also unregisters notifications and drains callbacks.
    with ExitStack() as pending:
        pending.callback(_cancel, connected, close, handle, None)
        if register(handle, _ACM, True, connected, None, None, None) == 0:
            stack.enter_context(pending.pop_all())


@contextmanager
def watch_network_changes(on_change):
    """Call on_change() on improved connectivity or a successful Wi-Fi join.

    The callback must only signal the worker. Windows waits for callbacks to
    return during cancellation, so close from the owning thread, never here.
    """
    def signal():
        callback = on_change
        if callback is not None:
            try:
                callback()
            except Exception:
                pass  # Never propagate a Python exception through a native callback.

    with ExitStack() as stack:
        try:
            if _load is not None:
                for subscribe in (_watch_ip, _watch_wifi):
                    try:
                        subscribe(stack, signal)
                    except (AttributeError, OSError, ct.ArgumentError):
                        pass  # Each source is optional. Periodic checks still run.
            yield
        finally:
            on_change = None
