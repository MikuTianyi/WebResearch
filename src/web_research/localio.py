"""Local CLI paths. Only use archives below a trusted local parent directory."""

import os
import re
import stat
from pathlib import Path

from .models import MAX_BYTES, ResearchError

if os.name == "nt":
    import ctypes as ct
    from ctypes.wintypes import BOOL, DWORD, LPVOID

    _adv = ct.WinDLL("advapi32", use_last_error=True)
    _kernel = ct.WinDLL("kernel32", use_last_error=True)

    class _SecurityAttributes(ct.Structure):
        _fields_ = [("length", DWORD), ("descriptor", LPVOID), ("inherit", BOOL)]

    def _user_sid():
        # GetCurrentProcessToken() is the Windows pseudo handle -4.
        token_user = ct.create_string_buffer(1024)
        if not _adv.GetTokenInformation(
            LPVOID(-4), 1, token_user, len(token_user), ct.byref(DWORD())
        ):
            raise ct.WinError(ct.get_last_error())
        user = ct.c_wchar_p()
        if not _adv.ConvertSidToStringSidW(LPVOID.from_buffer(token_user), ct.byref(user)):
            raise ct.WinError(ct.get_last_error())
        try:
            return user.value
        finally:
            _kernel.LocalFree(user)

    def _private_sddl():
        sid = _user_sid()
        # Protected DACL with inheritable full access for the current user.
        return f"O:{sid}D:P(A;OICI;FA;;;{sid})"

    def _mkdir(path):
        descriptor = LPVOID()
        if not _adv.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            _private_sddl(), 1, ct.byref(descriptor), None
        ):
            raise ct.WinError(ct.get_last_error())
        try:
            attr = _SecurityAttributes(ct.sizeof(_SecurityAttributes), descriptor, False)
            if not _kernel.CreateDirectoryW(str(path), ct.byref(attr)):
                raise ct.WinError(ct.get_last_error())
        finally:
            _kernel.LocalFree(descriptor)

    _OWNER_AND_DACL = 0x1 | 0x4

    def _canonical_policy(descriptor):
        # Windows may spell a numeric SID as an alias (e.g. LA). Serialize
        # both descriptors with the same API before comparing owner and ACEs.
        sddl = ct.c_wchar_p()
        if not _adv.ConvertSecurityDescriptorToStringSecurityDescriptorW(
            descriptor, 1, _OWNER_AND_DACL, ct.byref(sddl), None
        ):
            raise ct.WinError(ct.get_last_error())
        try:
            # AI records prior auto-inheritance processing. Keep protection
            # (P), all ACE flags, trustees and access masks exact.
            return sddl.value.replace("D:PAI(", "D:P(")
        finally:
            _kernel.LocalFree(sddl)

    def _private(path):
        descriptor = ct.create_string_buffer(4096)
        if not _adv.GetFileSecurityW(
            str(path), _OWNER_AND_DACL, descriptor, len(descriptor), ct.byref(DWORD())
        ):
            return False
        expected = LPVOID()
        if not _adv.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            _private_sddl(), 1, ct.byref(expected), None
        ):
            return False
        try:
            return _canonical_policy(descriptor) == _canonical_policy(expected)
        finally:
            _kernel.LocalFree(expected)

    def _check_drive(path):
        # No UNC, device namespace, mapped network drives or alternate data streams.
        if not re.fullmatch("[a-zA-Z]:", path.drive):
            raise ResearchError("invalid_path")
        for part in path.parts[1:]:
            if re.search(r'[\x00-\x1f:*?"<>|]|[ .]$', part) or re.match(
                r"(?i)^(CON(IN\$|OUT\$)?|PRN|AUX|NUL|(?:LPT|COM)[0-9¹²³]) *(?:\.|$)", part
            ):
                raise ResearchError("invalid_path")
        if _kernel.GetDriveTypeW(path.anchor) not in (2, 3, 5, 6):
            raise ResearchError("invalid_path")

else:

    def _mkdir(path):
        path.mkdir(mode=0o700)

    def _private(path):
        info = path.lstat()
        return info.st_uid == os.geteuid() and not info.st_mode & 0o077

    def _check_drive(path):
        if ":" in str(path) or str(path).startswith(("//", "\\")):
            raise ResearchError("invalid_path")
        # Linux may expose network filesystems under ordinary local path names.
        if Path("/proc/self/mountinfo").exists():
            for line in (
                Path("/proc/self/mountinfo").read_text(errors="surrogateescape").splitlines()
            ):
                mount, _, fs = line.partition(" - ")
                if fs.startswith(("nfs", "cifs", "smb", "fuse.", "autofs", "9p", "ceph")):
                    directory = re.sub(
                        r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), mount.split()[4]
                    )
                    if path.is_relative_to(directory):
                        raise ResearchError("invalid_path")


def _stat(path):
    info = path.lstat()
    if (
        stat.S_ISLNK(info.st_mode)
        or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        raise ResearchError("invalid_path")
    return info


def _local(path, *, create_parents=False):
    path = Path(path)
    if str(path).startswith(("//", "\\\\")):
        raise ResearchError("invalid_path")
    path = path.absolute()
    if not path.name or ".." in path.parts or "\x00" in str(path):
        raise ResearchError("invalid_path")
    _check_drive(path)
    for parent in reversed(path.parents):
        try:
            info = _stat(parent)
        except FileNotFoundError:
            if not create_parents:
                raise
            _mkdir(parent)
            info = _stat(parent)
        if not stat.S_ISDIR(info.st_mode):
            raise ResearchError("invalid_path")
    return path


def reserve(path: Path) -> None:
    """Create a new private output directory before doing any work."""
    try:
        path = _local(path, create_parents=True)
        _mkdir(path)
        verify_owner(path)
    except FileExistsError:
        raise ResearchError("output_exists") from None
    except (OSError, TypeError):
        raise ResearchError("output_unavailable") from None


def verify_owner(path: Path) -> None:
    """Check access policy again before reading an existing run."""
    try:
        path = _local(path)
        if not stat.S_ISDIR(_stat(path).st_mode) or not _private(path):
            raise ResearchError("access_denied")
    except (OSError, TypeError):
        raise ResearchError("access_denied") from None


def read_local(path: Path, limit: int = MAX_BYTES) -> bytes:
    """Read a bounded regular file, checking the actual opened file as well."""
    if type(limit) is not int or limit < 0:
        raise ResearchError("invalid_limit")
    try:
        path = _local(path)
        before = _stat(path)
        if not stat.S_ISREG(before.st_mode):
            raise ResearchError("invalid_file")
        flags = (
            os.O_RDONLY
            | getattr(os, "O_BINARY", 0)
            | getattr(os, "O_NONBLOCK", 0)
            | getattr(os, "O_NOFOLLOW", 0)
        )
        with os.fdopen(os.open(path, flags), "rb") as stream:
            current = os.fstat(stream.fileno())
            if not stat.S_ISREG(current.st_mode) or not os.path.samestat(before, current):
                raise ResearchError("invalid_file")
            if current.st_size > limit:
                raise ResearchError("file_too_large")
            content = stream.read(limit + 1)
            if len(content) > limit:
                raise ResearchError("file_too_large")
            return content
    except (OSError, TypeError, OverflowError):
        raise ResearchError("file_unavailable") from None
