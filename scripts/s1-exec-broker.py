#!/usr/bin/python3 -I
"""Root-owned entry point. No caller-controlled host paths, units or properties."""

import os
import re
import sys


ROOT = "/opt/dab-s1/root"
WORKER_EXECUTION_SECONDS = 1200
WORKER_CLEANUP_SECONDS = 120


def main():
    if os.geteuid() != 0 or len(sys.argv) < 3:
        return 2
    verb, identity, *extra = sys.argv[1:]
    if verb not in {"worker", "export", "verify", "stop-worker", "stop-verify", "inspect-worker", "opencode"}:
        return 2
    if not re.fullmatch(r"[a-f0-9]{32}", identity):
        return 2
    if verb == "opencode":
        if extra not in (["a"], ["b"]):
            return 2
    elif extra:
        return 2
    kind = "verify" if verb.endswith("verify") else "worker"
    unit = f"dab-s1-{kind[0]}-{identity}.service"
    env = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"}
    if verb.startswith("stop-"):
        os.execve("/usr/bin/systemctl", ["systemctl", "stop", "--", unit], env)
    if verb == "inspect-worker":
        os.execve("/usr/bin/systemctl", ["systemctl", "show", "--value",
                                          "-p", "ActiveState", "-p", "SubState",
                                          "--", unit], env)
    properties = {
        "Type": "exec", "RootDirectory": ROOT, "WorkingDirectory": "/tmp",
        "MountAPIVFS": "yes", "DynamicUser": "yes", "ProtectSystem": "strict",
        "ProtectHome": "yes", "PrivateTmp": "yes", "PrivateDevices": "yes",
        "PrivateNetwork": "yes", "RestrictAddressFamilies": "AF_UNIX",
        "ProtectProc": "invisible", "ProcSubset": "pid", "NoNewPrivileges": "yes",
        "CapabilityBoundingSet": "", "RestrictNamespaces": "yes", "RestrictSUIDSGID": "yes",
        "ProtectKernelTunables": "yes", "ProtectKernelModules": "yes", "ProtectControlGroups": "yes",
        "SystemCallFilter": "~@mount @reboot @swap @raw-io @privileged @debug io_uring_setup io_uring_enter io_uring_register",
        "MemoryMax": "512M", "MemorySwapMax": "0", "TasksMax": "48", "CPUQuota": "100%",
        "LimitFSIZE": "32M", "RuntimeMaxSec": "20s", "TimeoutStopSec": "2s",
        "UMask": "0077", "KillMode": "control-group", "BindReadOnlyPaths": "/usr/bin /usr/lib",
        "TemporaryFileSystem": "/tmp:size=128M /dev/shm:size=16M",
    }
    if kind == "worker":
        properties["StateDirectory"] = f"dab-s1/{identity}"
        properties["StateDirectoryMode"] = "0700"
    if verb == "verify":
        # Mock HTTP fixtures may bind loopback in the verifier's private network.
        # No host networking or inference socket is mounted for verification.
        properties.update(RestrictAddressFamilies="AF_UNIX AF_INET",
                          IPAddressDeny="any", IPAddressAllow="127.0.0.1/32")
    if verb == "opencode":
        route = extra[0]
        properties.update({
            "RestrictAddressFamilies": "AF_UNIX AF_INET",
            "IPAddressDeny": "any", "IPAddressAllow": "127.0.0.1/32",
            "MemoryMax": "1G", "TasksMax": "96",
            "RuntimeMaxSec": f"{WORKER_EXECUTION_SECONDS + WORKER_CLEANUP_SECONDS}s",
            "LimitCORE": "0", "LimitNOFILE": "256",
            "BindReadOnlyPaths": "/usr/bin /usr/lib /opt/dab-s1/opencode:/opencode "
                                 f"/run/dab-s1-inference/{route}.sock:/inference.sock",
        })
    args = ["systemd-run", "--system", "--quiet", "--collect", "--wait", "--pipe", f"--unit={unit}"]
    args.extend(f"--property={key}={value}" for key, value in properties.items())
    args.extend(["/usr/bin/python3", "-I", "/runner.py", verb, *extra])
    os.execve("/usr/bin/systemd-run", args, env)


if __name__ == "__main__":
    sys.exit(main())
