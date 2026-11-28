import ctypes
import os
from ctypes import wintypes


TARGET = "Codex/PolytechMoodle/ZAI"
CRED_TYPE_GENERIC = 1
CRED_PERSIST_LOCAL_MACHINE = 2
ERROR_NOT_FOUND = 1168


class Credential(ctypes.Structure):
    _fields_ = [
        ("Flags", wintypes.DWORD),
        ("Type", wintypes.DWORD),
        ("TargetName", wintypes.LPWSTR),
        ("Comment", wintypes.LPWSTR),
        ("LastWritten", wintypes.FILETIME),
        ("CredentialBlobSize", wintypes.DWORD),
        ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
        ("Persist", wintypes.DWORD),
        ("AttributeCount", wintypes.DWORD),
        ("Attributes", ctypes.c_void_p),
        ("TargetAlias", wintypes.LPWSTR),
        ("UserName", wintypes.LPWSTR),
    ]


if os.name == "nt":
    vault = ctypes.WinDLL("Advapi32.dll", use_last_error=True)
    credential_pointer = ctypes.POINTER(Credential)
    vault.CredReadW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(credential_pointer)]
    vault.CredReadW.restype = wintypes.BOOL
    vault.CredWriteW.argtypes = [credential_pointer, wintypes.DWORD]
    vault.CredWriteW.restype = wintypes.BOOL
    vault.CredFree.argtypes = [ctypes.c_void_p]
    vault.CredFree.restype = None


def read_glm_key() -> str | None:
    if os.name != "nt":
        return None
    result = credential_pointer()
    if not vault.CredReadW(TARGET, CRED_TYPE_GENERIC, 0, ctypes.byref(result)):
        error = ctypes.get_last_error()
        if error == ERROR_NOT_FOUND:
            return None
        raise ctypes.WinError(error)
    try:
        item = result.contents
        return ctypes.string_at(item.CredentialBlob, item.CredentialBlobSize).decode("utf-8")
    finally:
        vault.CredFree(result)


def save_glm_key(key: str):
    if os.name != "nt":
        raise OSError("Windows Credential Manager is unavailable.")
    if not key or any(char.isspace() for char in key):
        raise ValueError("Введите ключ Z.ai без пробелов.")
    secret = ctypes.create_string_buffer(key.encode("utf-8"))
    credential = Credential(
        Type=CRED_TYPE_GENERIC,
        TargetName=TARGET,
        CredentialBlobSize=len(secret) - 1,
        CredentialBlob=ctypes.cast(secret, ctypes.POINTER(ctypes.c_ubyte)),
        Persist=CRED_PERSIST_LOCAL_MACHINE,
        UserName="Z.ai",
    )
    try:
        if not vault.CredWriteW(ctypes.byref(credential), 0):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        ctypes.memset(secret, 0, len(secret))
