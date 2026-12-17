"""Hermetic checker tests; no mounts, root privileges, or live services."""

import importlib.util
import io
import os
from pathlib import Path
import stat
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock

import pytest


SPEC = importlib.util.spec_from_file_location("s1_storage_check", Path(__file__).with_name("s1-storage-check.py"))
CHECKER = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(CHECKER)
PATH = "/var/lib/private/dab-s1"
UUID = "01234567-89ab-cdef-0123-456789abcdef"
MOUNT = f"42 1 8:3 / {PATH} rw,nodev,nosuid - ext4 /dev/sda3 rw\n"


@pytest.fixture
def mounted(monkeypatch):
    root = Mock()
    root.resolve.return_value.as_posix.return_value = PATH
    parent = Mock()
    parent.stat.return_value = SimpleNamespace(st_uid=0, st_mode=0o755)
    root.parents = [parent]
    monkeypatch.setattr(CHECKER, "Path", Mock(return_value=root))
    fs = Mock(wraps=os)
    for flag in ("O_RDONLY", "O_DIRECTORY", "O_NOFOLLOW", "ST_RDONLY"):
        setattr(fs, flag, getattr(os, flag))
    fs.open.return_value = 99
    fs.close.return_value = None
    dev = os.makedev(8, 3)
    fs.fstat.return_value = SimpleNamespace(st_uid=0, st_gid=0, st_mode=0o700, st_dev=dev, st_ino=2)
    fs.stat.side_effect = lambda path, **_: (
        fs.fstat.return_value if path == PATH else SimpleNamespace(st_mode=stat.S_IFBLK, st_rdev=dev)
    )
    fs.fstatvfs.return_value = SimpleNamespace(f_blocks=2048, f_frsize=4096, f_files=1024, f_flag=0)
    monkeypatch.setattr(CHECKER, "os", fs)
    contents = {"/proc/self/fdinfo/99": "mnt_id:\t42\n", "/proc/self/mountinfo": MOUNT}
    monkeypatch.setattr(CHECKER, "open", lambda path, **_: io.StringIO(contents[path]), raising=False)
    probe = Mock(return_value=SimpleNamespace(stdout=UUID + "\n"))
    monkeypatch.setattr(CHECKER, "subprocess", SimpleNamespace(run=probe))
    return SimpleNamespace(root=root, parent=parent, fs=fs, contents=contents, probe=probe)


def test_accepts_exact_bounded_volume(mounted, capsys):
    CHECKER.check(PATH, UUID, 0, 0, 8388608, 1024)
    assert "8388608 bytes 1024 inodes" in capsys.readouterr().out
    mounted.probe.assert_called_once()
    mounted.fs.close.assert_called_once_with(99)


@pytest.mark.parametrize(("mountinfo", "fdinfo", "message"), [
    ("", "mnt_id:\t42\n", "exact, unstacked"),
    (MOUNT, "mnt_id:\t50\n", "exact, unstacked"),
    (MOUNT * 2, "mnt_id:\t42\n", "exact, unstacked"),
    (MOUNT.replace("8:3 / ", "8:3 /subdir "), "mnt_id:\t42\n", "whole-filesystem"),
    (MOUNT + MOUNT.replace(PATH, "/other"), "mnt_id:\t42\n", "no aliases"),
    (MOUNT + MOUNT.replace(PATH, PATH + "/child"), "mnt_id:\t42\n", "nested mount"),
    (MOUNT.replace("ext4", "tmpfs"), "mnt_id:\t42\n", "read-write ext4"),
    (MOUNT.replace("rw,nodev", "ro,nodev"), "mnt_id:\t42\n", "read-write ext4"),
])
def test_rejects_wrong_mount(mounted, mountinfo, fdinfo, message):
    mounted.contents.update({"/proc/self/mountinfo": mountinfo, "/proc/self/fdinfo/99": fdinfo})
    with pytest.raises(ValueError, match=message):
        CHECKER.check(PATH, UUID, 0, 0, 8388608, 1024)
    mounted.probe.assert_not_called()


@pytest.mark.parametrize(("max_bytes", "max_inodes"), [(8388607, 1024), (8388608, 1023)])
def test_rejects_excess_capacity(mounted, max_bytes, max_inodes):
    with pytest.raises(ValueError, match="exceeds bounds"):
        CHECKER.check(PATH, UUID, 0, 0, max_bytes, max_inodes)


def test_rejects_device_or_uuid_mismatch(mounted):
    with pytest.raises(ValueError, match="expected UUID device"):
        mounted.fs.stat.return_value = SimpleNamespace(st_mode=stat.S_IFBLK, st_rdev=os.makedev(8, 4))
        mounted.fs.stat.side_effect = None
        CHECKER.check(PATH, UUID, 0, 0, 8388608, 1024)
    mounted.fs.stat.return_value.st_rdev = os.makedev(8, 3)
    mounted.probe.return_value.stdout = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa\n"
    with pytest.raises(ValueError, match="superblock UUID mismatch"):
        CHECKER.check(PATH, UUID, 0, 0, 8388608, 1024)


def test_rejects_writable_ancestor_and_wrong_owner(mounted):
    mounted.parent.stat.return_value.st_mode = 0o777
    with pytest.raises(ValueError, match="untrusted mount ancestor"):
        CHECKER.check(PATH, UUID, 0, 0, 8388608, 1024)
    mounted.parent.stat.return_value.st_mode = 0o755
    with pytest.raises(ValueError, match="must be 2002:2002 mode 0700"):
        CHECKER.check(PATH, UUID, 2002, 2002, 8388608, 1024)


def test_cli_fails_closed_on_real_symlink(tmp_path):
    alias = tmp_path / "alias"
    alias.symlink_to(tmp_path, target_is_directory=True)
    result = subprocess.run(["/usr/bin/python3", "-I", SPEC.origin, str(alias), UUID,
                             "0", "0", "8388608", "1024"], capture_output=True, text=True, check=False)
    assert result.returncode == 1
    assert "no symlinks" in result.stderr
