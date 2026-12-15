# Dashboard Security

The dashboard exposes only authenticated, same-origin read APIs and static
assets. Runtime credentials stay in the server environment. Worker text is
escaped before DOM insertion and is treated as untrusted. Worktree labels are
display identifiers, not arbitrary filesystem browsing. No shell, RPC proxy,
dispatch, cancellation, approval, integration, or configuration endpoint is
available.

Use loopback or an authenticated SSH tunnel for previews. The trusted LAN
deployment binds only to `192.168.0.115`, allows `192.168.0.0/24` in the
application network gate, and preserves dashboard authentication. It is not a
public listener and has no router forwarding. Host firewall rules still require
root firewall permissions; nftables inspection was denied in the development
session. The PWA
service worker caches only the shell and bypasses `/api/`; snapshots and
credentials are not cached. Operational notifications contain no source code,
credentials, raw logs, or hidden reasoning.

Future Web Push would require HTTPS, browser permission, a PWA subscription and
rotation lifecycle, privacy review, delivery failure handling, and an approved
push infrastructure. It is not deployed or activated by this milestone.

## V1 deployment boundary

The dashboard should remain bound to loopback and be reached through the
existing authenticated SSH port forward. Its environment file contains the
runtime bearer token and must be mode `0600`; it is never served to the
browser. The dashboard has no database path, worker credentials, inference
endpoint, mutation operation, or public listener. The systemd unit adds
`NoNewPrivileges`, read-only system/home protection, namespace restrictions,
`LockPersonality`, a 512 MiB memory limit, and a 64-task limit. Device/kernel
isolation directives that are incompatible with this user service were removed
during commissioning after systemd rejected the unit before process startup;
the remaining sandbox was verified active.

M15 mobile/VPN/HTTPS work is deferred from V1. LAN or remote exposure requires
a separate operator-approved access boundary and is not enabled by these
artifacts.
