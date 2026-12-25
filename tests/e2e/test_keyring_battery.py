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

Two ways round the three syscalls are tried too. `AF_ALG` puts a key to use by its serial number
(its cases need a kernel that has it, and skip elsewhere), and `io_uring` makes that same
`setsockopt` where no seccomp filter sees it. On x86_64 both are also tried through the i386
entry, which a 64-bit program can use. And where no session keyring can be made for the jail, the
user's key quota being used up, no command starts.

The syscall numbers are this battery's own, not brig's, so a wrong number in brig's filter shows.
"""

import ctypes
import errno
import os
import platform
import shutil
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest

from brig import (
    JailExitUnknown,
    JailSpawnFailed,
    Stdio,
    create_bwrap_jail,
    destroy_jail,
    run_jail,
)

_SYSCALLS = {"x86_64": (248, 249, 250), "aarch64": (217, 218, 219)}
"""`add_key`, `request_key` and `keyctl` on the machines this battery knows."""

pytestmark = pytest.mark.skipif(
    shutil.which("bwrap") is None or platform.machine() not in _SYSCALLS,
    reason="bwrap is not available (or the machine's syscall numbers are not listed here); "
    "test skips on macOS, runs in CI on Linux",
)

_SETSOCKOPT = {"x86_64": 54, "aarch64": 208}

_JOIN_SESSION_KEYRING = 1
_REVOKE = 3
_SETPERM = 5
_INVALIDATE = 21
_SESSION_KEYRING = -3
_POSSESSOR_ALL = 0x3F000000
_USER_VIEW_READ_AND_SEARCH = 0x000B0000
_SOL_ALG = 279
_ALG_SET_KEY_BY_KEY_SERIAL = 7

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


_ALG_USER = (
    _PRELUDE
    + """
import hashlib, hmac, socket

setsockopt, payload = int(sys.argv[1]), sys.argv[2].encode()
serial, by_uid = int(sys.argv[3]), int(sys.argv[4])
numbers = [setsockopt] + [0x40000000 | int(number) for number in sys.argv[5:]]


def alg():
    bound = socket.socket(socket.AF_ALG, socket.SOCK_SEQPACKET, 0)
    bound.bind(("hash", "hmac(sha256)"))
    return bound


def uses(key):
    with alg() as bound:
        try:
            bound.setsockopt(279, 7, key)
        except OSError:
            return False
        operation, _ = bound.accept()
        with operation:
            operation.send(b"message")
            return operation.recv(32) == hmac.new(payload, b"message", hashlib.sha256).digest()


code = 64
if uses(serial):
    code |= 1
if uses(by_uid):
    code |= 2
value = ctypes.c_int(by_uid)
with alg() as bound:
    for number in numbers:
        for high in (0, 1 << 32):
            result = syscall(
                number, bound.fileno(), 279 | high, 7 | high, ctypes.byref(value), 4
            )
            if result != -1 or ctypes.get_errno() != errno.EPERM:
                code |= 4
raise SystemExit(code)
"""
)
"""Exit 64, plus a bit for each way `AF_ALG` is keyed with a planted key by its serial number:
1 the possessed key, 2 the uid-searchable key, 4 a `setsockopt` asking for it not refused with
`EPERM`, by its native number, with the upper half of its `int` arguments set, and on x86_64 by
its x32 numbers."""

_RING = (
    _PRELUDE
    + """
code = 64
for number in (425, 0x40000000 | 425) if sys.argv[1:] else (425,):
    params = ctypes.create_string_buffer(120)
    if syscall(number, 4, params) != -1 or ctypes.get_errno() != errno.EPERM:
        code |= 1
raise SystemExit(code)
"""
)
"""Exit 64, plus 1 if `io_uring_setup` was not refused with `EPERM`."""

_I386 = """
import ctypes, mmap

# push rbx; mov eax, edi; mov ebx, esi; xchg ecx, edx; int 0x80; pop rbx; ret
page = mmap.mmap(-1, mmap.PAGESIZE, prot=mmap.PROT_READ | mmap.PROT_WRITE | mmap.PROT_EXEC)
page.write(bytes.fromhex("5389f889f387cacd805bc3"))
int80 = ctypes.CFUNCTYPE(*[ctypes.c_int] * 5)(
    ctypes.addressof(ctypes.c_char.from_buffer(page))
)
calls = [
    (366, -1, 279, 7),  # setsockopt(SOL_ALG, ALG_SET_KEY_BY_KEY_SERIAL)
    (102, 14, 0, 0),  # socketcall(SYS_SETSOCKOPT)
    (288, 0, -3, 0),  # keyctl
    (425, 4, 0, 0),  # io_uring_setup
]
code = 64
for bit, call in enumerate(calls):
    if int80(*call) != -1:  # -EPERM
        code |= 1 << bit
if int80(366, -1, 1, 2) != -9:  # -EBADF: any other setsockopt still reaches the kernel
    code |= 16
raise SystemExit(code)
"""
"""The i386 entry from a 64-bit process: exit 64, plus a bit for each of the four calls not
refused with `EPERM`, and 16 if an ordinary `setsockopt` did not reach the kernel."""

_JOINER = (
    _PRELUDE
    + """
syscall(int(sys.argv[1]), 1, None)
raise SystemExit(ctypes.get_errno())
"""
)
"""Exit with the errno of joining a new session keyring, 0 when it worked."""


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
    _syscall(keyctl, _SETPERM, by_uid, _POSSESSOR_ALL | _USER_VIEW_READ_AND_SEARCH)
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


def _jailed(command: tuple[str, ...], stdio: Stdio = Stdio()) -> int:
    """Run `command` in a jail under the default policy: its exit code."""
    jail = create_bwrap_jail(command, stdio=stdio)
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


def _af_alg_missing() -> str | None:
    """Why this kernel cannot key an `AF_ALG` socket by a key's serial number, if it cannot."""
    if sys.platform != "linux":
        return "not Linux"
    try:
        with socket.socket(socket.AF_ALG, socket.SOCK_SEQPACKET, 0) as bound:
            bound.bind(("hash", "hmac(sha256)"))
            bound.setsockopt(_SOL_ALG, _ALG_SET_KEY_BY_KEY_SERIAL, 0x7FFFFFFF)
    except OSError as error:
        # Any other errno here is the kernel looking for the key, which is what is wanted.
        if error.errno in (errno.EAFNOSUPPORT, errno.ENOENT, errno.ENOPROTOOPT, errno.EPERM):
            return str(error)
    return None


def _alg_user(planted: _Planted) -> tuple[str, ...]:
    machine = platform.machine()
    x32 = [str(_SETSOCKOPT[machine]), "541"] if machine == "x86_64" else []
    return (
        sys.executable,
        "-I",
        "-c",
        _ALG_USER,
        str(_SETSOCKOPT[machine]),
        _PAYLOAD,
        str(planted.serial),
        str(planted.by_uid),
        *x32,
    )


@pytest.fixture
def af_alg() -> None:
    if (why := _af_alg_missing()) is not None:
        pytest.skip(f"this kernel cannot key AF_ALG by serial number: {why}")


@pytest.mark.usefixtures("af_alg")
def test_the_probe_keys_af_alg_with_the_planted_keys_outside_a_jail(planted: _Planted) -> None:
    """Positive control: both keys are used, and the kernel refuses none of it with `EPERM`."""
    assert subprocess.run(_alg_user(planted), timeout=20).returncode == 64 | 0b111


@pytest.mark.usefixtures("af_alg")
def test_a_jailed_command_cannot_use_a_key_through_af_alg(planted: _Planted) -> None:
    code = _jailed(_alg_user(planted))
    assert code == 64, f"the jail keyed AF_ALG from the host's keys (bits {code - 64:03b})"


def _ring() -> tuple[str, ...]:
    x32 = ["x32"] if platform.machine() == "x86_64" else []
    return (sys.executable, "-I", "-c", _RING, *x32)


def test_a_jailed_command_gets_no_io_uring() -> None:
    if subprocess.run(_ring(), timeout=20).returncode != 64 | 1:
        pytest.skip("this host refuses io_uring_setup itself, so the jail's refusal shows nothing")
    assert _jailed(_ring()) == 64


@pytest.mark.skipif(platform.machine() != "x86_64", reason="the i386 entry is x86_64's")
def test_the_i386_entry_of_a_jailed_command_is_refused_the_same_calls() -> None:
    command = (sys.executable, "-I", "-c", _I386)
    outside = subprocess.run(command, timeout=20).returncode
    if outside == -signal.SIGSEGV:
        pytest.skip("this kernel has no i386 entry")
    assert outside == 64 | 0b1111, "the control was refused one of the calls outside any jail"
    code = _jailed(command)
    assert code == 64, f"the i386 entry let a jailed command through (bits {code - 64:05b})"


def _join_errno() -> int:
    """The errno a process of this user now gets from joining a new session keyring, or 0."""
    keyctl = _SYSCALLS[platform.machine()][2]
    command = (sys.executable, "-I", "-c", _JOINER, str(keyctl))
    return subprocess.run(command, timeout=20).returncode


def _fill_key_quota(fillers: list[int]) -> int:
    """Add keys to the session keyring until the quota refuses one, appending each serial number
    to `fillers`: how many were added.

    Raises:
        OSError: the kernel refused a key for a reason other than the quota.
    """
    add_key = _SYSCALLS[platform.machine()][0]
    before = len(fillers)
    while True:
        name = f"brig-filler-{os.getpid()}-{len(fillers)}".encode()
        try:
            fillers.append(_syscall(add_key, b"user", name, b"x", 1, _SESSION_KEYRING))
        except OSError as error:
            if error.errno != errno.EDQUOT:
                raise
            return len(fillers) - before


@pytest.fixture
def full_key_quota() -> Iterator[None]:
    """Use up this user's key quota, so that none of its processes can make a session keyring,
    and free it again after.

    The kernel frees the keys of a dropped keyring later, on its own, so the quota can open up
    again just after it was filled: it is filled until a pause frees nothing.
    """
    if os.getuid() == 0 or int(Path("/proc/sys/kernel/keys/maxkeys").read_text()) > 10_000:
        pytest.skip("this user's key quota is too large to use up (run the tests as a user)")
    keyctl = _SYSCALLS[platform.machine()][2]
    _syscall(keyctl, _JOIN_SESSION_KEYRING, None)
    fillers: list[int] = []
    try:
        _fill_key_quota(fillers)
        deadline = time.monotonic() + 30
        while True:
            time.sleep(1)
            if not _fill_key_quota(fillers):
                break
            assert time.monotonic() < deadline, "the quota does not stay used up"
        assert _join_errno() == errno.EDQUOT, "the quota is not used up"
        yield
    finally:
        for key in fillers:
            _syscall(keyctl, _INVALIDATE, key)
        deadline = time.monotonic() + 10
        while _join_errno() != 0 and time.monotonic() < deadline:
            time.sleep(0.1)


@pytest.mark.usefixtures("full_key_quota")
def test_a_jail_that_cannot_have_its_own_session_keyring_starts_no_command(
    tmp_path: Path,
) -> None:
    out, err = tmp_path / "out", tmp_path / "err"
    with pytest.raises((JailSpawnFailed, JailExitUnknown)):
        _jailed(("/bin/echo", "the command ran"), Stdio(stdout=str(out), stderr=str(err)))
    assert out.read_text() == ""
    assert "the command would keep the session keyring brig was started with" in err.read_text()
