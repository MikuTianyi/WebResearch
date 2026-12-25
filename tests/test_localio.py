import os
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

from web_research.localio import read_local, reserve, verify_owner
from web_research.models import ResearchError


def test_private_archive(tmp_path):
    folder = tmp_path / "nested" / "本地存档"
    reserve(folder)
    verify_owner(folder)
    with pytest.raises(ResearchError, match="output_exists"):
        reserve(folder)
    file = folder / "in.txt"
    file.write_bytes(b"ok")
    assert read_local(file, limit=2) == b"ok"
    with pytest.raises(ResearchError, match="too_large"):
        read_local(file, limit=1)
    for invalid in (folder, folder / "missing"):
        with pytest.raises(ResearchError) as exc:
            read_local(invalid)
        assert str(tmp_path) not in str(exc.value)


@pytest.mark.parametrize(
    "name",
    [
        r"\\invalid\share\test",
        r"\\.\NUL",
        r"\\?\C:\file",
        "//host/share/file",
        "https://example.org/",
        "file://host/file",
        "data:secret",
    ],
)
def test_nonlocal_paths(name, monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("path reached stat before rejection")

    monkeypatch.setattr(Path, "lstat", unexpected)
    for func in (read_local, verify_owner, reserve):
        with pytest.raises(ResearchError):
            func(Path(name))


def test_reparse_ancestor(tmp_path, monkeypatch):
    original = Path.lstat

    def simulated_link(path):
        if path == tmp_path:
            return SimpleNamespace(
                st_mode=stat.S_IFDIR, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT
            )
        return original(path)

    monkeypatch.setattr(Path, "lstat", simulated_link)
    for func in (read_local, reserve, verify_owner):
        with pytest.raises(ResearchError, match="invalid_path"):
            func(tmp_path / "new")


def test_reject_links(tmp_path):
    file = tmp_path / "input"
    file.write_bytes(b"ok")
    link = tmp_path / "link"
    try:
        link.symlink_to(file)
    except OSError:
        pytest.skip("creating symlinks unavailable")
    with pytest.raises(ResearchError):
        read_local(link)
    nested = tmp_path / "nested"
    nested.symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(ResearchError):
        read_local(nested / file.name)
    with pytest.raises(ResearchError):
        reserve(nested / "out")


@pytest.mark.skipif(os.name != "posix", reason="Unix modes")
def test_posix_public_and_special(tmp_path):
    folder = tmp_path / "shared"
    reserve(folder)
    folder.chmod(0o755)
    with pytest.raises(ResearchError):
        verify_owner(folder)
    for special in (Path("/dev/null"), tmp_path / "pipe"):
        if special.name == "pipe":
            os.mkfifo(special)
        with pytest.raises(ResearchError):
            read_local(special)


@pytest.mark.skipif(os.name != "nt", reason="Windows ACLs and reserved devices")
def test_windows_private_and_special(tmp_path, monkeypatch):
    from web_research import localio

    archive = tmp_path / "mine"
    reserve(archive)
    verify_owner(archive)
    monkeypatch.setattr(localio, "_user_sid", lambda: "S-1-5-1")
    with pytest.raises(ResearchError):
        verify_owner(archive)
    for name in ("CON", "aux.txt", "LPT1", "COM2.txt", "file.txt:secret"):
        with pytest.raises(ResearchError):
            read_local(tmp_path / name)


@pytest.mark.skipif(os.name != "nt", reason="Windows security descriptors")
def test_archive_policy_accepts_equivalent_sids_but_not_broader_access(tmp_path, monkeypatch):
    import ctypes as ct

    from web_research import localio

    monkeypatch.setattr(localio, "_user_sid", lambda: "S-1-5-18")

    def read_policy(path, flags, buf, capacity, required):
        value = ct.c_void_p()
        size = ct.c_uint32()
        assert localio._adv.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            policy, 1, ct.byref(value), ct.byref(size)
        )
        try:
            assert size.value <= capacity
            ct.memmove(buf, value, size.value)
            return True
        finally:
            localio._kernel.LocalFree(value)

    monkeypatch.setattr(localio._adv, "GetFileSecurityW", read_policy)
    for policy in ("O:SYD:P(A;OICI;FA;;;SY)", "O:SYD:PAI(A;OICI;FA;;;SY)"):
        verify_owner(tmp_path)
    for policy in (
        "O:BAD:P(A;OICI;FA;;;SY)",
        "O:SYD:(A;OICI;FA;;;SY)",
        "O:SYD:P(A;OICI;FA;;;SY)(A;;FR;;;WD)",
        "O:SYD:P(A;OICI;FA;;;WD)",
    ):
        with pytest.raises(ResearchError, match="access_denied"):
            verify_owner(tmp_path)
