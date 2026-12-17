#!/usr/bin/python3 -I
"""Read-only startup check for one dedicated S1 ext4 filesystem (Linux)."""

import argparse
import os
from pathlib import Path
import re
import stat
import subprocess
import sys


def check(path, uuid, uid, gid, max_bytes, max_inodes):
    if not re.fullmatch(r"/[a-zA-Z0-9_./-]+", path) or Path(path).resolve(strict=True).as_posix() != path:
        raise ValueError("expected a canonical absolute mount path with no symlinks")
    for parent in Path(path).parents:
        st = parent.stat()
        if st.st_uid != 0 or st.st_mode & 0o022:
            raise ValueError(f"untrusted mount ancestor: {parent}")

    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        st = os.fstat(fd)
        if (st.st_uid, st.st_gid, stat.S_IMODE(st.st_mode)) != (uid, gid, 0o700):
            raise ValueError(f"mount root must be {uid}:{gid} mode 0700")
        with open(f"/proc/self/fdinfo/{fd}") as info:
            mount_id = next((line.split()[1] for line in info if line.startswith("mnt_id:")), None)
        with open("/proc/self/mountinfo", errors="surrogateescape") as info:
            mounts = [line.split() for line in info]
        exact = [entry for entry in mounts if entry[4] == path]
        if len(exact) != 1 or exact[0][0] != mount_id:
            raise ValueError("not an exact, unstacked mountpoint")
        entry = exact[0]
        if any(other[4].startswith(path + "/") for other in mounts):
            raise ValueError("unexpected nested mount")
        device_id = f"{os.major(st.st_dev)}:{os.minor(st.st_dev)}"
        if entry[2] != device_id or entry[3] != "/" or sum(other[2] == device_id for other in mounts) != 1:
            raise ValueError("expected a dedicated whole-filesystem mount with no aliases in this namespace")
        fstype, _, super_options = entry[entry.index("-", 6) + 1:]
        if (fstype != "ext4" or not {"rw", "nodev", "nosuid"} <= set(entry[5].split(","))
                or "rw" not in super_options.split(",")):
            raise ValueError("expected read-write ext4 with nodev,nosuid")

        device = f"/dev/disk/by-uuid/{uuid}"
        block = os.stat(device)
        if not stat.S_ISBLK(block.st_mode) or block.st_rdev != st.st_dev:
            raise ValueError("mounted block device does not match expected UUID device")
        probe = subprocess.run(["/usr/sbin/blkid", "-p", "-s", "UUID", "-o", "value", device],
                               check=True, capture_output=True, text=True, timeout=5)
        if probe.stdout.strip() != uuid:
            raise ValueError("block device superblock UUID mismatch")

        fs = os.fstatvfs(fd)
        size = fs.f_blocks * fs.f_frsize
        if not 0 < size <= max_bytes or not 0 < fs.f_files <= max_inodes or fs.f_flag & os.ST_RDONLY:
            raise ValueError(f"filesystem is read-only or exceeds bounds: {size} bytes, {fs.f_files} inodes")
        if not os.path.samestat(st, os.stat(path, follow_symlinks=False)):
            raise ValueError("mount path changed during check")
        print(f"S1 storage OK: {path} {uuid} {size} bytes {fs.f_files} inodes")
    finally:
        os.close(fd)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path")
    parser.add_argument("uuid", help="lowercase ext4 filesystem UUID")
    parser.add_argument("uid", type=int)
    parser.add_argument("gid", type=int)
    parser.add_argument("max_bytes", type=int)
    parser.add_argument("max_inodes", type=int)
    args = parser.parse_args()
    if not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", args.uuid):
        parser.error("invalid ext4 UUID")
    if min(args.uid, args.gid) < 0 or min(args.max_bytes, args.max_inodes) <= 0:
        parser.error("invalid owner or limits")
    try:
        check(**vars(args))
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"S1 storage check failed ({args.path}): {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
