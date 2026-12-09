"""Keep one secret (the Anthropic API key) in the operating system's own password store.

* Linux and other freedesktop systems: the Secret Service (KWallet, GNOME Keyring...) via `secret-tool`.
* macOS: the login Keychain via `security`, fed through stdin so the key never shows up in `ps`.
* Windows: Credential Manager via the Win32 Cred* API.

Every function returns quietly (None / False) when no store is available, so the caller can fall
back to a private file.
"""

from __future__ import annotations

import shutil
import subprocess
import sys

SERVICE = "cppgraph"
ACCOUNT = "anthropic-api-key"
LABEL = "cppgraph: Anthropic API key"
_SECRET_ATTRS = ["service", SERVICE, "account", ACCOUNT]
_WIN_TARGET = f"{SERVICE}:{ACCOUNT}"


def name() -> str:
    if sys.platform == "win32":
        return "Windows Credential Manager"
    if sys.platform == "darwin":
        return "macOS Keychain"
    return "system keyring"


def available() -> bool:
    if sys.platform == "win32":
        return True
    if sys.platform == "darwin":
        return bool(shutil.which("security"))
    return bool(shutil.which("secret-tool"))


def get() -> str | None:
    try:
        if sys.platform == "win32":
            return _win_get()
        if sys.platform == "darwin":
            return _mac_get()
        return _linux_get()
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def set(secret: str) -> bool:  # noqa: A001 - mirrors get()
    try:
        if sys.platform == "win32":
            ok = _win_set(secret)
        elif sys.platform == "darwin":
            ok = _mac_set(secret)
        else:
            ok = _linux_set(secret)
    except (OSError, subprocess.SubprocessError, ValueError):
        return False
    return ok and get() == secret


def delete() -> None:
    try:
        if sys.platform == "win32":
            _win_delete()
        elif sys.platform == "darwin":
            subprocess.run(["security", "delete-generic-password", "-s", SERVICE, "-a", ACCOUNT],
                           capture_output=True, timeout=10)
        elif shutil.which("secret-tool"):
            subprocess.run(["secret-tool", "clear", *_SECRET_ATTRS], capture_output=True, timeout=8)
    except (OSError, subprocess.SubprocessError):
        pass


# -- Linux -------------------------------------------------------------------------------------


def _linux_get():
    exe = shutil.which("secret-tool")
    if not exe:
        return None
    r = subprocess.run([exe, "lookup", *_SECRET_ATTRS], capture_output=True, text=True, timeout=8)
    key = r.stdout.strip()
    return key if r.returncode == 0 and key else None


def _linux_set(secret):
    exe = shutil.which("secret-tool")
    if not exe:
        return False
    r = subprocess.run([exe, "store", f"--label={LABEL}", *_SECRET_ATTRS], input=secret,
                       capture_output=True, text=True, timeout=60)
    return r.returncode == 0


# -- macOS -------------------------------------------------------------------------------------


def _mac_get():
    if not shutil.which("security"):
        return None
    r = subprocess.run(["security", "find-generic-password", "-s", SERVICE, "-a", ACCOUNT, "-w"],
                       capture_output=True, text=True, timeout=10)
    key = r.stdout.strip()
    return key if r.returncode == 0 and key else None


def _mac_set(secret):
    if not shutil.which("security"):
        return False
    if '"' in secret or "\\" in secret or "\n" in secret:
        return False
    # `security -i` reads commands from stdin, so the key is not on any command line.
    cmd = f'add-generic-password -U -s {SERVICE} -a {ACCOUNT} -l "{LABEL}" -w "{secret}"\n'
    r = subprocess.run(["security", "-i"], input=cmd, capture_output=True, text=True, timeout=30)
    return r.returncode == 0


# -- Windows -----------------------------------------------------------------------------------


def _win_api():
    import ctypes
    from ctypes import wintypes

    class CREDENTIAL(ctypes.Structure):
        _fields_ = [("Flags", wintypes.DWORD), ("Type", wintypes.DWORD), ("TargetName", wintypes.LPWSTR),
                    ("Comment", wintypes.LPWSTR), ("LastWritten", wintypes.FILETIME),
                    ("CredentialBlobSize", wintypes.DWORD), ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
                    ("Persist", wintypes.DWORD), ("AttributeCount", wintypes.DWORD), ("Attributes", ctypes.c_void_p),
                    ("TargetAlias", wintypes.LPWSTR), ("UserName", wintypes.LPWSTR)]

    adv = ctypes.WinDLL("advapi32", use_last_error=True)
    adv.CredReadW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(ctypes.POINTER(CREDENTIAL))]
    adv.CredWriteW.argtypes = [ctypes.POINTER(CREDENTIAL), wintypes.DWORD]
    adv.CredDeleteW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
    adv.CredFree.argtypes = [ctypes.c_void_p]
    return ctypes, CREDENTIAL, adv


_CRED_TYPE_GENERIC = 1
_CRED_PERSIST_LOCAL_MACHINE = 2


def _win_get():
    ctypes, CREDENTIAL, adv = _win_api()
    p = ctypes.POINTER(CREDENTIAL)()
    if not adv.CredReadW(_WIN_TARGET, _CRED_TYPE_GENERIC, 0, ctypes.byref(p)):
        return None
    try:
        c = p.contents
        blob = ctypes.string_at(c.CredentialBlob, c.CredentialBlobSize)
        return blob.decode("utf-8").strip() or None
    finally:
        adv.CredFree(p)


def _win_set(secret):
    ctypes, CREDENTIAL, adv = _win_api()
    data = secret.encode("utf-8")
    blob = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
    c = CREDENTIAL()
    c.Type = _CRED_TYPE_GENERIC
    c.TargetName = _WIN_TARGET
    c.Comment = LABEL
    c.CredentialBlobSize = len(data)
    c.CredentialBlob = ctypes.cast(blob, ctypes.POINTER(ctypes.c_ubyte))
    c.Persist = _CRED_PERSIST_LOCAL_MACHINE
    c.UserName = ACCOUNT
    return bool(adv.CredWriteW(ctypes.byref(c), 0))


def _win_delete():
    _ctypes, _c, adv = _win_api()
    adv.CredDeleteW(_WIN_TARGET, _CRED_TYPE_GENERIC, 0)
