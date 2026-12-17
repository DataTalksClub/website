"""Credential profile storage and origin resolution for ``dtc``."""

from __future__ import annotations

import json
import os
from pathlib import Path
from urllib.parse import urlsplit

DEFAULT_URL = "https://datatalks.club"

_WINDOWS_SYSTEM_SID = "S-1-5-18"
_WINDOWS_ADMINISTRATORS_SID = "S-1-5-32-544"
_WINDOWS_OWNER_RIGHTS_SID = "S-1-3-4"


class ConfigError(RuntimeError):
    """Invalid configuration or missing credentials."""


def _windows_security_apis():
    """Return configured Win32 advapi32/kernel32 handles and ctypes structs."""
    import ctypes
    from ctypes import wintypes

    class _AclSizeInformation(ctypes.Structure):
        _fields_ = [
            ("AceCount", wintypes.DWORD),
            ("AclBytesInUse", wintypes.DWORD),
            ("AclBytesFree", wintypes.DWORD),
        ]

    class _AceHeader(ctypes.Structure):
        _fields_ = [
            ("AceType", ctypes.c_ubyte),
            ("AceFlags", ctypes.c_ubyte),
            ("AceSize", ctypes.c_ushort),
        ]

    class _SidAndAttributes(ctypes.Structure):
        _fields_ = [
            ("Sid", ctypes.c_void_p),
            ("Attributes", wintypes.DWORD),
        ]

    class _TokenUser(ctypes.Structure):
        _fields_ = [("User", _SidAndAttributes)]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetCurrentProcess.argtypes = []
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
    kernel32.LocalFree.restype = wintypes.HLOCAL

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    advapi32.OpenProcessToken.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.HANDLE),
    ]
    advapi32.OpenProcessToken.restype = wintypes.BOOL
    advapi32.GetTokenInformation.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    advapi32.GetTokenInformation.restype = wintypes.BOOL
    advapi32.ConvertSidToStringSidW.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    advapi32.ConvertSidToStringSidW.restype = wintypes.BOOL
    advapi32.GetNamedSecurityInfoW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    advapi32.GetNamedSecurityInfoW.restype = wintypes.DWORD
    advapi32.SetNamedSecurityInfoW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    advapi32.SetNamedSecurityInfoW.restype = wintypes.DWORD
    advapi32.GetAclInformation.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
    ]
    advapi32.GetAclInformation.restype = wintypes.BOOL
    advapi32.GetAce.argtypes = [
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    advapi32.GetAce.restype = wintypes.BOOL
    advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(wintypes.ULONG),
    ]
    advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL
    advapi32.GetSecurityDescriptorDacl.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.BOOL),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(wintypes.BOOL),
    ]
    advapi32.GetSecurityDescriptorDacl.restype = wintypes.BOOL

    return ctypes, wintypes, kernel32, advapi32, _AclSizeInformation, _AceHeader, _TokenUser


def _windows_sid_to_string(ctypes, kernel32, advapi32, psid: int) -> str:
    str_ptr = ctypes.c_void_p()
    if not advapi32.ConvertSidToStringSidW(psid, ctypes.byref(str_ptr)):
        err = ctypes.get_last_error()
        raise OSError(err, f"ConvertSidToStringSidW failed ({err})")
    try:
        return ctypes.wstring_at(str_ptr.value)
    finally:
        kernel32.LocalFree(str_ptr.value)


def _windows_current_user_sid() -> str:
    ctypes, wintypes, kernel32, advapi32, _AclSizeInformation, _AceHeader, _TokenUser = (
        _windows_security_apis()
    )
    token_query = 0x0008
    token_user_class = 1
    token_handle = wintypes.HANDLE()
    if not advapi32.OpenProcessToken(
        kernel32.GetCurrentProcess(), token_query, ctypes.byref(token_handle)
    ):
        err = ctypes.get_last_error()
        raise OSError(err, f"OpenProcessToken failed ({err})")
    try:
        needed = wintypes.DWORD(0)
        advapi32.GetTokenInformation(token_handle, token_user_class, None, 0, ctypes.byref(needed))
        if not needed.value:
            err = ctypes.get_last_error()
            raise OSError(err, f"GetTokenInformation size query failed ({err})")
        buf = ctypes.create_string_buffer(needed.value)
        if not advapi32.GetTokenInformation(
            token_handle, token_user_class, buf, needed.value, ctypes.byref(needed)
        ):
            err = ctypes.get_last_error()
            raise OSError(err, f"GetTokenInformation failed ({err})")
        token_user = _TokenUser.from_buffer_copy(buf)
        return _windows_sid_to_string(ctypes, kernel32, advapi32, token_user.User.Sid)
    finally:
        kernel32.CloseHandle(token_handle)


def _restrict_windows_profile_acl(path: Path) -> None:
    """Restrict a credential profile on Windows to the current user only."""
    ctypes, wintypes, kernel32, advapi32, *_ = _windows_security_apis()
    se_file_object = 1
    dacl_security_information = 0x00000004
    protected_dacl_security_information = 0x80000000
    sddl_revision_1 = 1

    user_sid = _windows_current_user_sid()
    sddl = f"D:P(A;;FA;;;{user_sid})"
    sd = ctypes.c_void_p()
    if not advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        sddl, sddl_revision_1, ctypes.byref(sd), None
    ):
        err = ctypes.get_last_error()
        raise ConfigError(f"Cannot build Windows ACL for credential profile: error {err}")
    try:
        dacl_present = wintypes.BOOL()
        dacl_defaulted = wintypes.BOOL()
        dacl = ctypes.c_void_p()
        if not advapi32.GetSecurityDescriptorDacl(
            sd,
            ctypes.byref(dacl_present),
            ctypes.byref(dacl),
            ctypes.byref(dacl_defaulted),
        ):
            err = ctypes.get_last_error()
            raise ConfigError(f"Cannot read generated Windows DACL: error {err}")
        status = advapi32.SetNamedSecurityInfoW(
            str(path),
            se_file_object,
            dacl_security_information | protected_dacl_security_information,
            None,
            None,
            dacl,
            None,
        )
        if status != 0:
            raise ConfigError(
                f"Cannot restrict Windows ACL on credential profile {path}: error {status}"
            )
    finally:
        kernel32.LocalFree(sd)


def _check_windows_profile_acl(path: Path) -> None:
    """Verify a Windows credential profile is only accessible to its owner/system/admins."""
    ctypes, _wintypes, kernel32, advapi32, _AclSizeInformation, _AceHeader, _TokenUser = (
        _windows_security_apis()
    )
    se_file_object = 1
    owner_security_information = 0x00000001
    dacl_security_information = 0x00000004
    acl_size_information_class = 2
    access_allowed_ace_type = 0
    access_denied_ace_type = 1
    inherit_only_ace = 0x08

    try:
        current_user_sid = _windows_current_user_sid()
    except OSError as exc:
        raise ConfigError(f"Cannot determine current Windows user SID: {exc}") from exc

    owner_sid = ctypes.c_void_p()
    dacl = ctypes.c_void_p()
    sd = ctypes.c_void_p()
    status = advapi32.GetNamedSecurityInfoW(
        str(path),
        se_file_object,
        owner_security_information | dacl_security_information,
        ctypes.byref(owner_sid),
        None,
        ctypes.byref(dacl),
        None,
        ctypes.byref(sd),
    )
    if status != 0:
        raise ConfigError(
            f"Cannot inspect Windows ACL for credential profile {path}: error {status}"
        )
    try:
        if not owner_sid.value:
            raise ConfigError(f"Credential profile {path} has no Windows owner.")
        owner_str = _windows_sid_to_string(ctypes, kernel32, advapi32, owner_sid.value)
        allowed_owners = {current_user_sid, _WINDOWS_SYSTEM_SID, _WINDOWS_ADMINISTRATORS_SID}
        if owner_str not in allowed_owners:
            raise ConfigError(f"Credential profile {path} must be owned by the current user.")
        if not dacl.value:
            raise ConfigError(f"Credential profile {path} has an unrestricted Windows ACL.")
        acl_info = _AclSizeInformation()
        if not advapi32.GetAclInformation(
            dacl,
            ctypes.byref(acl_info),
            ctypes.sizeof(acl_info),
            acl_size_information_class,
        ):
            err = ctypes.get_last_error()
            raise ConfigError(
                f"Cannot read Windows DACL entries for credential profile {path}: error {err}"
            )
        allowed_trustees = {
            current_user_sid,
            _WINDOWS_SYSTEM_SID,
            _WINDOWS_ADMINISTRATORS_SID,
            _WINDOWS_OWNER_RIGHTS_SID,
        }
        for idx in range(acl_info.AceCount):
            ace_ptr = ctypes.c_void_p()
            if not advapi32.GetAce(dacl, idx, ctypes.byref(ace_ptr)):
                err = ctypes.get_last_error()
                raise ConfigError(
                    f"Cannot read Windows ACE {idx} for credential profile {path}: error {err}"
                )
            header = _AceHeader.from_address(ace_ptr.value)
            if header.AceFlags & inherit_only_ace:
                continue
            if header.AceType == access_denied_ace_type:
                continue
            if header.AceType != access_allowed_ace_type:
                raise ConfigError(
                    f"Credential profile {path} has an unsupported Windows ACL entry."
                )
            trustee_sid = _windows_sid_to_string(ctypes, kernel32, advapi32, ace_ptr.value + 8)
            if trustee_sid not in allowed_trustees:
                raise ConfigError(
                    f"Credential profile {path} is accessible to other Windows accounts."
                )
    except OSError as exc:
        raise ConfigError(
            f"Cannot inspect Windows ACL for credential profile {path}: {exc}"
        ) from exc
    finally:
        kernel32.LocalFree(sd)


def _is_windows() -> bool:
    return os.name == "nt"


def _check_profile_permissions(path: Path) -> None:
    if _is_windows():
        _check_windows_profile_acl(path)
        return
    mode = path.stat().st_mode & 0o777
    if mode & 0o077:
        raise ConfigError(f"Credential profile {path} must have mode 0600.")


def profile_path() -> Path:
    raw = os.getenv("DTC_PROFILE_PATH", "~/.config/dtc/credentials.json")
    return Path(raw).expanduser()


#: Written inside the Slack reviewer profile. ``dtc slack login`` replaces only
#: a file that carries it, never one that holds some other credential.
SLACK_REVIEWER_PURPOSE = "slack-reviewer"
SLACK_RECOVERY_PURPOSE = "slack-recovery"


def slack_reviewer_profile_path() -> Path:
    """Where ``dtc slack login`` saves a Slack reviewer credential.

    Its own file beside the default profile, so signing in as a reviewer never
    replaces the profile the other commands use.
    """
    default = profile_path()
    return default.with_name(f"{default.stem}-slack-reviewer{default.suffix}")


def slack_recovery_profile_path() -> Path:
    default = profile_path()
    return default.with_name(f"{default.stem}-slack-recovery{default.suffix}")


def read_profile(path: Path | None = None) -> dict[str, str]:
    path = path or profile_path()
    if not path.exists():
        return {}
    _check_profile_permissions(path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ConfigError(f"Cannot read credential profile: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError("Credential profile must be a JSON object.")
    return {str(k): str(v) for k, v in data.items() if isinstance(v, str)}


def write_profile(profile: dict[str, str], path: Path | None = None) -> Path:
    path = path or profile_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    if not _is_windows():
        path.parent.chmod(0o700)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        if _is_windows():
            os.close(fd)
            _restrict_windows_profile_acl(tmp)
            with tmp.open("w", encoding="utf-8") as handle:
                json.dump(profile, handle, indent=2)
                handle.write("\n")
        else:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(profile, handle, indent=2)
                handle.write("\n")
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    tmp.replace(path)
    return path


def clear_profile() -> None:
    path = profile_path()
    if path.exists():
        path.unlink()


def clear_slack_reviewer_profile() -> Path | None:
    """Remove the Slack reviewer profile; return its path when there was one."""
    path = slack_reviewer_profile_path()
    if path.exists():
        path.unlink()
        return path
    return None


def clear_slack_recovery_profile() -> Path | None:
    path = slack_recovery_profile_path()
    try:
        if read_profile(path).get("purpose") != SLACK_RECOVERY_PURPOSE:
            return None
    except ConfigError:
        return None
    path.unlink(missing_ok=True)
    return path


def _validated_origin(base: str) -> str:
    parsed = urlsplit(base)
    if (
        parsed.username
        or not parsed.hostname
        or parsed.password
        or parsed.query
        or parsed.fragment
        or parsed.path not in {"", "/"}
    ):
        raise ConfigError("Use an origin URL without credentials, path, or query.")
    if parsed.scheme != "https" and not (
        parsed.scheme == "http" and parsed.hostname in {"localhost", "127.0.0.1", "::1"}
    ):
        raise ConfigError("Use HTTPS, or HTTP on localhost.")
    if parsed.hostname == "prod.datatalks.club":
        raise ConfigError(
            "prod.datatalks.club is retired. Sign in at https://datatalks.club using "
            "'dtc login --url https://datatalks.club' or the relevant 'dtc slack' login command."
        )
    return base


def resolve_origin(url: str | None = None) -> str:
    profile = read_profile()
    base = (url or os.getenv("DTC_URL") or profile.get("url") or DEFAULT_URL).rstrip("/")
    return _validated_origin(base)


def read_slack_profiles() -> tuple[dict[str, str], dict[str, str]]:
    """The default profile and the Slack reviewer profile."""
    return read_profile(), read_profile(slack_reviewer_profile_path())


def slack_origin(
    url: str | None, first_profile: dict[str, str], second_profile: dict[str, str]
) -> str:
    """The origin every ``dtc slack`` command signs in to or talks to."""
    base = (
        url
        or os.getenv("DTC_URL")
        or first_profile.get("url")
        or second_profile.get("url")
        or DEFAULT_URL
    ).rstrip("/")
    return _validated_origin(base)


def resolve_credentials(url: str | None = None, token: str | None = None) -> tuple[str, str]:
    base = resolve_origin(url)
    profile = read_profile()
    secret = token or os.getenv("DTC_TOKEN")
    if not secret and profile.get("url") == base:
        secret = profile.get("token")
    if not secret:
        raise ConfigError("Not logged in. Run 'dtc login' or set DTC_TOKEN.")
    return base, secret
