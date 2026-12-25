---
id: TASK-0062
title: A jailed process can read the session keyring of whoever started the jail
status: To Do
assignee: []
created_date: 2026-11-10 17:16
updated_date: '2026-12-25T15:53:00Z'
labels:
  - security
  - size-2
dependencies: []
type: bug
ordinal: 57000
---

## Description

<!-- SECTION:DESCRIPTION:BEGIN -->
From bh-02's port onto bruk-io/brig v0.1.0, bh-02 TASK-0219 (high). Measured on the old in-repo brig (bh-02 commit d0c3a416 (its in-repo libs/brig, removed by bh-02's port to this brig)), in a Docker container with seccomp unconfined: the process that started the jail joined a session keyring as a login does and added a key, and a jailed program with namespaces found it and read its payload. One jail or two made no difference, and the old brig's bwrap jail had no seccomp filter. Check this brig: does a jailed process see the starter's session keyring, on a bare Linux host as well as in a container? A likely fix, untried: join a new session keyring (KEYCTL_JOIN_SESSION_KEYRING) per jailed process.
<!-- SECTION:DESCRIPTION:END -->

## Acceptance Criteria
<!-- AC:BEGIN -->
- [x] #1 A jailed process cannot read keys in the session keyring of the process that started the jail, shown by a test with a control
- [x] #2 The measurement says whether a bare Linux host was exposed
<!-- AC:END -->

## Implementation Notes

<!-- SECTION:NOTES:BEGIN -->
Fixed on branch fix/session-keyring. The Linux supervisor gives each jail a session keyring of its own and refuses to start the command where the join fails for any reason but ENOSYS: a used up key quota, or a seccomp filter around brig that refuses keyctl (so a brig jail does not nest). A seccomp filter on every process of the jail fails with EPERM add_key, request_key, keyctl, a setsockopt keying AF_ALG by a key serial number, every setsockopt through socketcall (i386, ppc64le, s390x: the arguments are in memory), and io_uring_setup (a ring would make that setsockopt where no filter sees it).

The session keyring and the three refused syscalls are not enough alone: AF_ALG puts a key to use by its serial number with none of them, a key its uid may search needs no possession, and a jail left holding the starter's keyring could use possessed keys that way.

Measured with tests/e2e/test_keyring_battery.py on Ubuntu 24.04 6.8 kernels booted under QEMU with no container (x86_64 and aarch64, software emulation, unprivileged user), and in Docker Desktop (aarch64, where the AF_ALG cases skip). AC #2: a Linux host with no container was exposed (those VMs, not bare metal).

Left as is: /proc/keys in the jail lists serial numbers and descriptions, not payloads, of keys the uid may view. A 32-bit interpreter on a 64-bit kernel calls the wrong number for the join. The ppc64le, s390x, riscv64 and 32-bit arm numbers are checked against kernel headers, not run.
<!-- SECTION:NOTES:END -->
