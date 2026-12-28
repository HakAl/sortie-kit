"""Process-group execution with bounded output capture, timeout, and clean reaping.

Each child runs in its own process group (process_group=0). Descendants that
inherit the group are signaled together on timeout or stop. A process group
does not contain descendants that deliberately call setsid() or setpgid().
"""
from __future__ import annotations

import errno
import os
from pathlib import Path
import select
import signal
import subprocess
import time
from typing import Callable, Mapping, Protocol

from .models import ExecResult

DEFAULT_MAX_STDOUT = 16 * 1024 * 1024
DEFAULT_MAX_STDERR = 1 * 1024 * 1024
DEFAULT_DRAIN_GRACE = 0.5
DEFAULT_STOP_BOUND = 1.0


class OwnedChild(subprocess.Popen):
    """Subprocess running in its own process group (pgid == pid)."""

    def _signal_group(self, sig: int) -> None:
        try:
            os.killpg(self.pid, sig)
        except PermissionError:
            # macOS can return EPERM for a group whose leader exited but is unreaped.
            self.poll()
            os.killpg(self.pid, sig)

    def group_alive(self) -> bool:
        self.poll()
        try:
            self._signal_group(0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            # macOS EPERM while leader is exiting; treat as still alive so cleanup retries safely.
            return True

    def send_signal(self, sig: int) -> None:
        try:
            self._signal_group(sig)
        except ProcessLookupError:
            pass


def stop_group(
    child: OwnedChild | subprocess.Popen,
    seconds: float = DEFAULT_STOP_BOUND,
    *,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] | None = None,
) -> bool:
    """Stop the child's process group within `seconds` and reap the leader.

    Returns True only when both the process group is gone and the leader has been
    reaped. Returns False if cleanup could not be confirmed within the bound.
    """
    sleep_fn = time.sleep if sleep is None else sleep
    alive = getattr(child, "group_alive", None) or (lambda: child.poll() is None)
    bound = max(0.05, float(seconds))
    end = clock() + bound
    grace = end - bound / 2.0
    asked = False
    killed = False
    gone = False
    while True:
        try:
            if not alive():
                gone = True
                break
            if not asked:
                child.send_signal(signal.SIGTERM)
                asked = True
            elif not killed and clock() >= grace:
                child.send_signal(signal.SIGKILL)
                killed = True
        except PermissionError:
            pass
        if clock() >= end:
            break
        sleep_fn(min(0.02, max(0.001, end - clock())))
    while child.poll() is None and clock() < end:
        sleep_fn(min(0.02, max(0.001, end - clock())))
    return gone and child.poll() is not None


def _drain_fd(fd: int, buf: bytearray, limit: int, max_reads: int = 4) -> tuple[bool, bool, bool]:
    """Read up to `max_reads` chunks from non-blocking fd; returns (eof, truncated, failed)."""
    truncated = False
    for _ in range(max_reads):
        try:
            chunk = os.read(fd, 65536)
        except InterruptedError:
            continue
        except BlockingIOError:
            return False, truncated, False
        except OSError as exc:
            if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                return False, truncated, False
            if exc.errno == errno.EINTR:
                continue
            return True, truncated, True
        if not chunk:
            return True, truncated, False
        room = limit - len(buf)
        if room > 0:
            buf.extend(chunk[:room])
        if len(chunk) > max(0, room):
            truncated = True
    return False, truncated, False


def _close_quietly(fd: int) -> None:
    try:
        os.close(fd)
    except OSError:
        pass


def run_command(
    argv: list[str],
    *,
    cwd: Path,
    timeout_seconds: float,
    env: Mapping[str, str] | None = None,
    max_stdout_bytes: int = DEFAULT_MAX_STDOUT,
    max_stderr_bytes: int = DEFAULT_MAX_STDERR,
    drain_grace: float = DEFAULT_DRAIN_GRACE,
    stop_bound: float = DEFAULT_STOP_BOUND,
    clock: Callable[[], float] = time.monotonic,
) -> ExecResult:
    """Run argv in an isolated process group with bounded capture and cleanup."""
    start = clock()
    deadline = start + max(0.1, float(timeout_seconds))
    try:
        child = OwnedChild(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=str(cwd),
            env=dict(env) if env is not None else None,
            process_group=0,
        )
    except OSError as exc:
        return ExecResult(
            exit_code=None,
            timed_out=False,
            elapsed_seconds=round(clock() - start, 3),
            stdout=b"",
            stderr=b"",
            cleanup_confirmed=True,
            error=f"failed to start process: {exc}",
        )

    assert child.stdout is not None and child.stderr is not None
    out_fd = child.stdout.fileno()
    err_fd = child.stderr.fileno()
    os.set_blocking(out_fd, False)
    os.set_blocking(err_fd, False)

    out_buf = bytearray()
    err_buf = bytearray()
    out_trunc = False
    err_trunc = False
    open_fds: dict[int, str] = {out_fd: "out", err_fd: "err"}
    timed_out = False
    pipe_drained = True
    cleanup_confirmed = True
    interrupted = False
    exit_deadline: float | None = None

    try:
        while True:
            now = clock()
            exited = child.poll() is not None
            if exited and exit_deadline is None:
                exit_deadline = now + max(0.05, float(drain_grace))
            if not exited and now >= deadline:
                timed_out = True
                break
            if exited and not open_fds:
                break
            if exited and exit_deadline is not None and now >= exit_deadline:
                pipe_drained = False
                break

            wait_until = exit_deadline if (exited and exit_deadline is not None) else deadline
            timeout = min(0.05, max(0.0, wait_until - now))
            if open_fds:
                try:
                    ready, _, _ = select.select(list(open_fds), [], [], timeout)
                except (InterruptedError, ValueError):
                    ready = []
                for fd in ready:
                    kind = open_fds.get(fd)
                    if kind == "out":
                        eof, trunc, failed = _drain_fd(fd, out_buf, max_stdout_bytes)
                        out_trunc = out_trunc or trunc
                    else:
                        eof, trunc, failed = _drain_fd(fd, err_buf, max_stderr_bytes)
                        err_trunc = err_trunc or trunc
                    if failed:
                        pipe_drained = False
                    if eof:
                        open_fds.pop(fd, None)
            else:
                if timeout > 0:
                    time.sleep(min(0.02, timeout))
    except KeyboardInterrupt:
        interrupted = True
        cleanup_confirmed = stop_group(child, stop_bound, clock=clock)
        raise
    finally:
        try:
            child.stdout.close()
        except OSError:
            pass
        try:
            child.stderr.close()
        except OSError:
            pass
        if not interrupted and (timed_out or not pipe_drained or child.poll() is None or child.group_alive()):
            cleanup_confirmed = stop_group(child, stop_bound, clock=clock)

    return ExecResult(
        exit_code=child.returncode,
        timed_out=timed_out,
        elapsed_seconds=round(clock() - start, 3),
        stdout=bytes(out_buf),
        stderr=bytes(err_buf),
        stdout_truncated=out_trunc,
        stderr_truncated=err_trunc,
        pipe_drained=pipe_drained,
        cleanup_confirmed=cleanup_confirmed,
    )


class Runner(Protocol):
    """Injectable execution interface for unit tests."""

    def run(
        self,
        argv: list[str],
        *,
        cwd: Path,
        timeout_seconds: float,
        env: Mapping[str, str] | None = None,
    ) -> ExecResult:
        ...


class SubprocessRunner:
    """Default production runner backed by OwnedChild process groups."""

    def run(
        self,
        argv: list[str],
        *,
        cwd: Path,
        timeout_seconds: float,
        env: Mapping[str, str] | None = None,
    ) -> ExecResult:
        return run_command(argv, cwd=cwd, timeout_seconds=timeout_seconds, env=env)
