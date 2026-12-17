# S1 production trial: bounded persistent storage

**Operator runbook only.** Nothing here installs, enables, or starts a production
runtime, broker, or inference service. The gate is for a dedicated **system**
runtime unit, not the repo's user-unit template. Do not open the trial with a
user unit, a standalone bridge process, or another broker caller that bypasses
the gate. The runtime account should have only the separately reviewed fixed
broker permission, not access to the guard as a sudo command or general sudo.
This runbook does not change the runtime's execution or privilege policy.

## Layout and bounds

Use two dedicated, fully allocated block volumes (fixed partitions or thick LVs
on persistent storage) with ext4. No thin provisioning, sparse images, tmpfs,
shared writable mounts, online growth, or quotas. Two filesystems keep worker
exhaustion from consuming quarantine capacity. The limits are aggregate, not
per activation. In this example:

| Role | Exact host mount | Owner/mode | Device size | Max filesystem inodes |
| --- | --- | --- | --- | --- |
| S1 `StateDirectory` parent | `/var/lib/private/dab-s1` | `0:0` / `0700` | 1 GiB | 32,768 |
| Trusted runtime quarantine | `/var/lib/dab-trial-quarantine` (example) | runtime UID:GID / `0700` | 256 MiB | 8,192 |

Only systemd manages the individual `/var/lib/private/dab-s1/<id>` directories
and the public `/var/lib/dab-s1` view/symlinks. Do not mount on the public view,
change existing child ownership, or expose the quarantine to a worker. Mount
the quarantine volume at the exact configured `secure_execution.quarantine_root`
(for an existing database, keep its already-bound path). Use a canonical path
with no symlink components and root-owned, non-group/world-writable ancestors;
the two paths must be disjoint. If the bound path is unsuitable, stop and plan
a separate supported migration; do not edit the database binding. These bounds
do not cover the runtime database, authoritative Git objects/refs, host logs,
or backup storage. Size the volumes for existing use, metadata and trial
headroom, then record the chosen limits. No automatic resize or eviction.

## Stage and migrate (separate change approval)

1. Fence all dispatch, retries, exports, new broker calls, and automatic
   runtime starts. Stop the runtime and check that no S1 unit/job or broker
   process is still running or queued. For example, inspect
   `systemctl list-units --all 'dab-s1-[wv]-*.service'` and
   `systemctl list-jobs`. Keep the fence throughout the procedure. Inventory
   both source trees and the runtime binding, including unfinished actions;
   check mounts and aliases with `findmnt`, and usage with `du`, `df -B1` and
   `df -i`. Inspect the public `/var/lib/dab-s1` view too; do not proceed if
   it contains independent data rather than systemd-managed links. Stop if
   either source tree has submounts, unexpected links/mountpoints at its root,
   or unexplained files. Save a consistent offline backup of both
   trees, runtime database (including any SQLite sidecars), config, authoritative
   refs/objects and old service/storage config. Preserve owner IDs, ACLs,
   xattrs, hardlinks and symlinks without following symlinks. Verify the backup.
2. Allocate **new, empty** dedicated devices. Use `lsblk -f`,
   `wipefs -n "$STATE_DEV"`, `wipefs -n "$QUAR_DEV"`, and
   `blockdev --getsize64` on each to confirm identity, absence of signatures
   and expected size. Verify they are different block devices, not mounted or
   used by anything else, and that neither is the old state/backup device.
   Only then format (`mkfs` destroys data; do not use `-F`):

   ```sh
   mkfs.ext4 -m 0 -N 32768 "$STATE_DEV"
   mkfs.ext4 -m 0 -N 8192 "$QUAR_DEV"
   blkid -p "$STATE_DEV" "$QUAR_DEV"
   ```

3. On the host as root, move each existing directory aside by same-filesystem
   rename while offline. For example, set `TARGET` to one exact mount path at a
   time and run the following only after validating step 1 and that its parent
   is already trusted. Record each printed `BACKUP` location; do not use a
   recursive move/copy fallback. If the target never existed, skip the move.
   An old tree must not be left hidden below the new mount.

   ```sh
   BACKUP=$(mktemp -d -- "$(dirname -- "$TARGET")/.s1-precutover.XXXXXXXX")
   printf '%s\n' "$BACKUP/original"
   mv -T -- "$TARGET" "$BACKUP/original"
   ```

   For each now-absent target, create an **empty immutable fallback** on the
   underlying host filesystem. Stop on any failure (including unsupported
   immutable directories); do not rely on `chmod` to stop PID 1 from creating
   the StateDirectory. Keep this protection for the life of the trial.

   ```sh
   mkdir -m 000 -- "$TARGET"
   chattr +i -- "$TARGET"
   lsattr -d -- "$TARGET"                         # require i
   ```

   In this fenced window, an attempted `mkdir "$TARGET/fallback-probe"` as
   root must fail with `Operation not permitted`. An unexpected success is a
   stop condition. Check both underlying paths **before** mounting. Leave
   `/var/lib/private` and the systemd-created public links alone.
4. Stage the future `/etc/fstab` entries below, substituting actual UUIDs and
   paths. `noauto` avoids mounting just because of boot; the explicit system
   dependencies below still pull the mounts in. Do not add automounts or a
   second mount for either device. Derive each mount unit name with
   `systemd-escape --path --suffix=mount "$TARGET"`. With the runtime still
   fenced, `systemctl daemon-reload`, then `systemctl start` **only** the two
   named mount units. Inspect each with `findmnt --mountpoint "$TARGET"` and
   verify the UUID/device before copying or changing permissions.

   ```fstab
   UUID=<state-uuid> /var/lib/private/dab-s1 ext4 noauto,nodev,nosuid 0 2
   UUID=<quarantine-uuid> /var/lib/dab-trial-quarantine ext4 noauto,nodev,nosuid,noexec 0 2
   ```

5. For each mounted destination, remove the **fresh** `lost+found` only if
   empty (`rmdir -- "$TARGET/lost+found"`), then copy and compare the saved tree
   if one existed. Run as root, stop on rsync error or any itemized difference
   from the dry run, and never run that comparison with `-n` removed. Ensure
   the exact root owner/mode from the table (non-recursively) and check `df`
   for byte and inode headroom. Flush the mounted filesystem with
   `sync -f "$TARGET"`. Keep the original and offline backup.

   ```sh
   rsync -aHAXSx --numeric-ids -- "$BACKUP/original/" "$TARGET/"
   rsync -aHAXSxnci --delete --numeric-ids -- "$BACKUP/original/" "$TARGET/"
   ```

## Startup gate (example, do not activate)

Under separate authorization, install the checker root-owned in a trusted
directory (for example `install -o root -g root -m 0644
scripts/s1-storage-check.py /opt/dab-s1/storage-check.py`). Run it as host root
with real `/proc` and access to the block devices. For the dedicated **system**
runtime unit, review this drop-in (replace all placeholders and mount names):

```ini
[Unit]
BindsTo=var-lib-private-dab\x2ds1.mount var-lib-dab\x2dtrial\x2dquarantine.mount
After=var-lib-private-dab\x2ds1.mount var-lib-dab\x2dtrial\x2dquarantine.mount

[Service]
ExecStartPre=+/usr/bin/python3 -I /opt/dab-s1/storage-check.py /var/lib/private/dab-s1 <state-uuid> 0 0 1073741824 32768
ExecStartPre=+/usr/bin/python3 -I /opt/dab-s1/storage-check.py /var/lib/dab-trial-quarantine <quarantine-uuid> <runtime-uid> <runtime-gid> 268435456 8192
```

The checks fail startup on nonzero exit. They compare the opened directory's
mount ID against kernel mount metadata, require the entire dedicated ext4
filesystem (not a subdirectory bind), and reject stacked, aliased and nested
mounts visible in the checking namespace. They verify the real block device
and on-disk UUID, canonical ownership/mode, writable `nodev,nosuid` mount and
live `statvfs` byte/inode totals. The operator provisions and verifies the
fixed **device** size separately. The `+` prefix is for host metadata access,
not to run the runtime as root. Confirm the checker sees PID 1's storage layout;
do not use a runtime namespace that redirects these paths. Review locally with
`systemd-analyze verify` using the final unit configuration. Run both checks
manually with the exact pre-start arguments, inspect `df -B1` and `df -i`, and
record the results. Before trial approval, use a disposable system with the
same layout and an inert test service in place of the runtime. Verify that
missing or wrong mounts prevent service startup, that normal mount-unit stop
also stops the service, and that writes cannot fall through to either fallback.
Verify that a disposable `DynamicUser` StateDirectory lands on the expected
device, that a test file persists across unmount/remount, and that the test
volumes independently return ENOSPC on byte and inode exhaustion.

`BindsTo` plus ordering stops the runtime if a required mount goes away; the
immutable empty fallbacks prevent in-flight or later calls from spilling onto
the host root filesystem. This does not defend against a root operator
remounting a different filesystem or changing the configuration behind a
running trial. Always fence before storage changes. Do not start or enable
the production runtime as part of storage setup or acceptance.

## Observe and clean up manually

Watch both bytes and inodes (`df -B1 -- "$STATE" "$QUARANTINE"` and
`df -i -- "$STATE" "$QUARANTINE"`). Stop new work before either limit; ENOSPC
can leave durable start or transfer evidence unresolved. Preserve the evidence,
do not clear `started`/`cancelled` markers to force a retry, and do not remount
onto an unbounded parent. For maintenance, re-fence and quiesce as in step 1,
re-run the mount checks, and correlate each exact `worker-<id>/binding.json`
and `transfer-*/binding.json` (the latter has a `worker` ID and candidate)
with durable activation, action/receipt, and delivery records. A stopped unit,
old timestamp, `action.json`, `candidate.pack`, or even `validated.json` alone
does not prove the action or candidate lifecycle is resolved. A candidate may
still need to be exported from the worker repo before any transfer journal
exists. Keep the worker state and all related evidence if any export, transfer,
review, retry, or disposition is unresolved or unclear. In particular, never
delete the only copy of a candidate.

For a specifically identified terminal, fenced activation with no outstanding
candidate dependency (or an explicitly recorded final abandonment), archive and
verify the exact private `<id>` directory on independent backup storage. Only
then, with the broker still fenced, root may remove that one confirmed 32-hex
child, e.g. `rm -rf --one-file-system -- "$STATE/$ID"` **after** checking the
ID, real mount, non-symlink child and absence of submounts. Do not operate on
the public systemd links, use globs, or batch-delete by age. Retain quarantine
journals and candidate refs by default; archive/reclaim trusted evidence only
under a separate retention decision that proves no replay or audit dependency.
If nothing is eligible, stop the trial rather than destroying recovery data.

## Rollback

Keep the runtime, broker callers and auto-start fenced. Back up the **current**
mounted data and matching runtime DB/authoritative repository while offline if
any cutover writes may have occurred. Never replace current state with the
pre-cutover copy just because the mount failed. Choose a consistent recovery
point: before any writes, restore the saved original directories by rename;
after writes, reverse-migrate the verified current data with ownership and
metadata intact (or use a coordinated restore of the full consistent snapshot).
Keep both volumes and backups until reconciliation is complete.

Stop/unmount only the exact two mounts, normally (no force or lazy unmount),
and verify they and their submounts are absent and fallback directories are
empty. Revert only the new fstab entries and runtime drop-in as appropriate;
reload systemd with the runtime still fenced. Only **after** verifying the
mounts are absent, use `chattr -i` and `rmdir` on the fallback directories and
restore at the original canonical paths. Do not reformat or delete the volumes.
A rollback to unbounded storage is recovery-only, not permission to resume the
S1 production trial. Keep it fenced pending a separately approved bounded setup.

## Approved deviation: loop-backed volumes (2026-12-17)

The operator explicitly authorized provisioning the two bounded volumes as
loop devices backed by fully preallocated, non-sparse backing files on the
root ext4 filesystem, because thor128 has a single fully partitioned NVMe and
no dedicated free block device. This is a documented deviation from the
"fixed partitions or thick LVs" requirement above; the isolation objectives
are preserved as far as the hardware allows.

- Backing files: `/var/lib/dab-trial-backing/dab-s1-state.img` (1 GiB) and
  `/var/lib/dab-trial-backing/dab-trial-quarantine.img` (256 MiB), created with
  `fallocate` (no holes), root-owned `0644`, directory root-owned `0755`.
- The loop devices are attached at provisioning time and remounted persistently
  via explicit root-owned systemd `.mount` units (loop-capable, `noauto`
  semantics: started only by the runtime unit's `BindsTo`/`After=` ordering),
  not by `UUID=` fstab entries, because loop device nodes are transient across
  reboots while the filesystem UUID inside each image is stable.
- `mkfs.ext4 -m 0 -N 32768` / `-N 8192` fix the inode counts exactly as the
  table above requires; the startup guards, owner/mode requirements, mount
  options (`nodev,nosuid`, plus `noexec` for quarantine), immutable fallback
  directories, fail-closed behavior on mount loss, and byte/inode bounds are
  unchanged.
- Residual risk accepted by the operator: both volumes share the root disk's
  capacity pool and failure domain. The backing files are fully allocated at
  creation, so a volume cannot grow beyond its bound and cannot overcommit the
  root filesystem beyond its recorded size; root filesystem exhaustion can
  still affect the images, which the recorded capacity stop thresholds cover.
- No partitioning was performed and no unrelated storage was modified.

Cost-first applicability: principles 1, 4 and 5 are implemented by a local,
deterministic metadata check with no inference or credentials; principle 15 is
covered by the documented offline copy/verification and rollback, with real
mount/systemd acceptance still required. Principles 2, 3 and 6-14 concern
model orchestration and are unchanged/not applicable to this storage change.
