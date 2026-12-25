"""TASK-0062: a jailed command reaches no key in the kernel's keyrings.

The kernel's keyrings are no namespace `--unshare-all` unshares: a process inherits its session
keyring from whoever started it, and possessing it is what lets it read the keys in it. So a
command jailed by a logged-in process read that login's secrets. This plants dummy keys in the
session keyring of the process that starts the jail, as a login does, and looks for them from the
command. The positive control is the same probe run as a plain child of the same process, outside
any jail, where it finds and reads every one.

One key is readable by its uid without being possessed, so a jail with a session keyring of its
own would still read it by its serial number: only refusing the syscalls keeps it out. Another is
visible only to a process that possesses it, so its line in `/proc/keys` (no syscall of the three)
says whether the jail still holds the starter's keyring.

No jailed command can add a key either, so none can hand one to a sibling or to another jail.

The syscall numbers are this battery's own, not brig's, so a wrong number in brig's filter shows.
"""

import ctypes
import os
import platform
import shutil
import subprocess
import sys
from collections.abc import Iterator
from dataclasses import dataclass

import pytest

from brig import create_bwrap_jail, destroy_jail, run_jail

_SYSCALLS = {"x86_64": (248, 249, 250), "aarch64": (217, 218, 219)}
"""`add_key`, `request_key` and `keyctl` on the machines this battery knows."""

pytestmark = pytest.mark.skipif(
    shutil.which("bwrap") is None or platform.machine() not in _SYSCALLS,
    reason="bwrap is not available (or the machine's syscall numbers are not listed here); "
    "test skips on macOS, runs in CI on Linux",
)

_JOIN_SESSION_KEYRING = 1
_REVOKE = 3
_SETPERM = 5
_SESSION_KEYRING = -3
_POSSESSOR_ALL = 0x3F000000
_USER_VIEW_AND_READ = 0x00030000

_PAYLOAD = "brig-planted-dummy-secret"

_PRELUDE = """
import ctypes, errno, sys

libc = ctypes.CDLL(None, use_errno=True)
libc.syscall.restype = ctypes.c_long


def syscall(number, *args):
    ctypes.set_errno(0)
    return libc.syscall(
        ctypes.c_long(number),
        *[ctypes.c_long(a) if isinstance(a, int) else a for a in args],
    )
"""

_SEEKER = (
    _PRELUDE
    + """
keyctl, payload = int(sys.argv[1]), sys.argv[2].encode()
name, by_uid_name, held_name = sys.argv[3:6]
serial, by_uid = int(sys.argv[6]), int(sys.argv[7])


def reads(key):
    buffer = ctypes.create_string_buffer(256)
    length = syscall(keyctl, 11, key, buffer, 256)
    return length > 0 and buffer.raw[:length] == payload


found = syscall(keyctl, 10, -3, b"user", name.encode(), 0)
code = 64
if found > 0:
    code |= 1
if found > 0 and reads(found):
    code |= 2
if reads(serial):
    code |= 4
if reads(by_uid):
    code |= 8
with open("/proc/keys") as listing:
    if held_name in listing.read():
        code |= 16
raise SystemExit(code)
"""
)
"""Exit 64, plus a bit for each way the planted keys are reached: 1 found by name in the session
keyring, 2 read once found, 4 read by serial number, 8 the uid-readable key read by serial
number, 16 the possessor-only key listed in `/proc/keys`."""

_ALL_REACHED = 64 | 1 | 2 | 4 | 8 | 16

_CALLER = (
    _PRELUDE
    + """
add_key, request_key, keyctl = (int(number) for number in sys.argv[1:4])
x32 = 0x40000000 if len(sys.argv) > 4 else 0
calls = [
    (add_key, b"user", b"brig-jail-key", b"x", 1, -3),
    (request_key, b"user", b"brig-no-such-key", None, 0),
    (keyctl, 0, -3, 0),
]
code = 64
for bit, (number, *args) in enumerate(calls):
    for each in {number, number | x32}:
        if syscall(each, *args) != -1 or ctypes.get_errno() != errno.EPERM:
            code |= 1 << bit
raise SystemExit(code)
"""
)
"""Exit 64, plus a bit for each of `add_key` (1), `request_key` (2) and `keyctl` (4) the kernel
did not refuse with `EPERM`, by its native number and, on x86_64, its x32 one too."""


@dataclass(frozen=True)
class _Planted:
    """The keys planted in this process's session keyring: their names and serial numbers."""

    name: str
    serial: int
    by_uid_name: str
    by_uid: int
    held_name: str
    held: int


def _syscall(number: int, *args: int | bytes | None) -> int:
    """Make one raw syscall in this process.

    Raises:
        OSError: the kernel refused it.
    """
    libc = ctypes.CDLL(None, use_errno=True)
    libc.syscall.restype = ctypes.c_long
    result = libc.syscall(
        ctypes.c_long(number), *[ctypes.c_long(a) if isinstance(a, int) else a for a in args]
    )
    if result == -1:
        raise OSError(ctypes.get_errno(), os.strerror(ctypes.get_errno()))
    return int(result)


@pytest.fixture
def planted() -> Iterator[_Planted]:
    """Join a session keyring, as a login does, and add dummy keys to it; revoke them after."""
    add_key, _, keyctl = _SYSCALLS[platform.machine()]
    _syscall(keyctl, _JOIN_SESSION_KEYRING, None)

    def plant(name: str) -> int:
        return _syscall(add_key, b"user", name.encode(), _PAYLOAD.encode(), len(_PAYLOAD), -3)

    names = [f"brig-planted-{kind}-{os.getpid()}" for kind in ("plain", "by-uid", "held")]
    serial, by_uid, held = (plant(name) for name in names)
    _syscall(keyctl, _SETPERM, by_uid, _POSSESSOR_ALL | _USER_VIEW_AND_READ)
    _syscall(keyctl, _SETPERM, held, _POSSESSOR_ALL)
    yield _Planted(names[0], serial, names[1], by_uid, names[2], held)
    for key in (serial, by_uid, held):
        _syscall(keyctl, _REVOKE, key)


def _seeker(planted: _Planted) -> tuple[str, ...]:
    keyctl = _SYSCALLS[platform.machine()][2]
    return (
        sys.executable,
        "-I",
        "-c",
        _SEEKER,
        str(keyctl),
        _PAYLOAD,
        planted.name,
        planted.by_uid_name,
        planted.held_name,
        str(planted.serial),
        str(planted.by_uid),
    )


def _caller() -> tuple[str, ...]:
    machine = platform.machine()
    numbers = [str(number) for number in _SYSCALLS[machine]]
    x32 = ["x32"] if machine == "x86_64" else []
    return (sys.executable, "-I", "-c", _CALLER, *numbers, *x32)


def _jailed(command: tuple[str, ...]) -> int:
    """Run `command` in a jail under the default policy: its exit code."""
    jail = create_bwrap_jail(command)
    try:
        return run_jail(jail, timeout_s=20)
    finally:
        destroy_jail(jail)


def test_the_probe_reaches_every_planted_key_outside_a_jail(planted: _Planted) -> None:
    """Positive control: a plain child of this process inherits its session keyring."""
    assert subprocess.run(_seeker(planted), timeout=20).returncode == _ALL_REACHED


def test_a_jailed_command_reaches_no_key_of_the_process_that_started_it(
    planted: _Planted,
) -> None:
    code = _jailed(_seeker(planted))
    assert code == 64, f"the jail reached the host's keys (bits {code - 64:05b})"


def test_the_keyring_syscalls_work_outside_a_jail() -> None:
    """Positive control: none of the three is refused with `EPERM` here."""
    assert subprocess.run(_caller(), timeout=20).returncode == 64 | 0b111


def test_a_jailed_command_is_refused_every_keyring_syscall() -> None:
    code = _jailed(_caller())
    assert code == 64, f"the kernel let a jailed command through (bits {code - 64:03b})"
