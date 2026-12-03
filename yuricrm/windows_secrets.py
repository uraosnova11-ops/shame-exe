"""Small DPAPI wrapper used to keep map API keys local to the Windows user."""
import ctypes
from ctypes import wintypes


class SecretStorageError(RuntimeError):
    pass


class DATA_BLOB(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_ubyte))]


def _blob(data=b""):
    buf = ctypes.create_string_buffer(data)
    return DATA_BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte))), buf


def _crypt(data, decrypt=False):
    if not hasattr(ctypes, "windll"):
        raise SecretStorageError("Защищённое хранилище доступно только в Windows")
    source, keep = _blob(data)
    result = DATA_BLOB()
    flags = 0x1  # CRYPTPROTECT_UI_FORBIDDEN
    fn = ctypes.windll.crypt32.CryptUnprotectData if decrypt else ctypes.windll.crypt32.CryptProtectData
    if decrypt:
        ok = fn(ctypes.byref(source), None, None, None, None, flags, ctypes.byref(result))
    else:
        ok = fn(ctypes.byref(source), "YuriCRM", None, None, None, flags, ctypes.byref(result))
    if not ok:
        raise SecretStorageError("Windows не смогла открыть защищённые настройки")
    try:
        return ctypes.string_at(result.pbData, result.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(result.pbData)


def protect(data):
    return _crypt(data, False)


def unprotect(data):
    return _crypt(data, True)

