"""Run child processes with reliable timeouts, cancellation, and decoding."""

import locale
import os
import signal
import subprocess
import tempfile
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Literal

POLL_SECONDS = 0.05
MAX_CAPTURE_BYTES = 2_000_000
MAX_OUTPUT_BYTES = 50_000_000
_CREATE_SUSPENDED = 0x00000004

StopReason = Literal["timeout", "cancelled", "output_limit"]


@dataclass(frozen=True)
class ProcessResult:
    returncode: int
    stdout: str
    stderr: str
    stopped: StopReason | None = None


def decode_output(data: bytes) -> str:
    """Decode as UTF-8, then the system encoding; never fail or return None."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        try:
            text = data.decode(locale.getpreferredencoding(False))
        except (LookupError, UnicodeDecodeError):
            text = data.decode("utf-8", errors="replace")
    return text.replace("\r\n", "\n")


def run_process(
    command: Sequence[str],
    *,
    cwd: Path,
    timeout: float,
    is_cancelled: Callable[[], bool] | None = None,
    input_bytes: bytes = b"",
) -> ProcessResult:
    """Run a command, killing its whole process tree if it has to be stopped.

    Output goes to temporary files instead of pipes, so a surviving descendant
    that inherited the handles cannot keep the caller waiting.
    """
    with (
        tempfile.TemporaryFile() as stdin,
        tempfile.TemporaryFile() as stdout,
        tempfile.TemporaryFile() as stderr,
    ):
        stdin.write(input_bytes)
        stdin.seek(0)
        tree = _ProcessTree(command, cwd, stdin, stdout, stderr)
        stopped: StopReason | None = None
        deadline = time.monotonic() + timeout
        try:
            while True:
                try:
                    tree.process.wait(timeout=POLL_SECONDS)
                    break
                except subprocess.TimeoutExpired:
                    pass
                if is_cancelled is not None and is_cancelled():
                    stopped = "cancelled"
                elif time.monotonic() >= deadline:
                    stopped = "timeout"
                elif _size(stdout) + _size(stderr) > MAX_OUTPUT_BYTES:
                    stopped = "output_limit"
                if stopped is not None:
                    tree.kill()
                    break
        except BaseException:
            tree.kill()
            raise
        finally:
            tree.close()
        return ProcessResult(
            returncode=tree.process.returncode,
            stdout=_read_capture(stdout),
            stderr=_read_capture(stderr),
            stopped=stopped,
        )


def _size(file: IO[bytes]) -> int:
    return os.fstat(file.fileno()).st_size


def _read_capture(file: IO[bytes]) -> str:
    size = _size(file)
    file.seek(0)
    if size <= MAX_CAPTURE_BYTES:
        return decode_output(file.read(MAX_CAPTURE_BYTES))
    half = MAX_CAPTURE_BYTES // 2
    head = file.read(half)
    file.seek(size - half)
    tail = file.read(half)
    omitted = size - 2 * half
    return (
        head.decode("utf-8", errors="replace")
        + f"\n[{omitted} bytes omitted]\n"
        + tail.decode("utf-8", errors="replace")
    ).replace("\r\n", "\n")


class _ProcessTree:
    """A child process plus the means to kill all of its descendants."""

    def __init__(
        self,
        command: Sequence[str],
        cwd: Path,
        stdin: IO[bytes],
        stdout: IO[bytes],
        stderr: IO[bytes],
    ) -> None:
        self._job: int | None = None
        if os.name != "nt":
            self.process = subprocess.Popen(
                list(command),
                cwd=cwd,
                stdin=stdin,
                stdout=stdout,
                stderr=stderr,
                start_new_session=True,
            )
            return
        # Git Bash breaks the parent/child chain that taskkill relies on. A job
        # object tracks every descendant. Starting suspended means nothing can
        # be spawned before the process has joined the job.
        self.process = subprocess.Popen(
            list(command),
            cwd=cwd,
            stdin=stdin,
            stdout=stdout,
            stderr=stderr,
            creationflags=_CREATE_SUSPENDED,
        )
        try:
            self._job = _windows_job(self.process)
            _windows_resume(self.process)
        except BaseException:
            self.process.kill()
            self.process.wait()
            self.close()
            raise

    def kill(self) -> None:
        if os.name != "nt":
            try:
                os.killpg(self.process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        elif self._job is not None:
            _kernel32().TerminateJobObject(self._job, 1)
        else:
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(self.process.pid)],
                check=False,
                capture_output=True,
            )
        self.process.kill()
        self.process.wait()

    def close(self) -> None:
        if self._job is not None:
            _kernel32().CloseHandle(self._job)
            self._job = None


def _kernel32():
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
    kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    return kernel32


def _windows_job(process: subprocess.Popen) -> int | None:
    kernel32 = _kernel32()
    job = kernel32.CreateJobObjectW(None, None)
    if not job:
        return None
    if not kernel32.AssignProcessToJobObject(job, int(process._handle)):
        kernel32.CloseHandle(job)
        return None
    return job


def _windows_resume(process: subprocess.Popen) -> None:
    import ctypes
    from ctypes import wintypes

    resume = ctypes.WinDLL("ntdll").NtResumeProcess
    resume.argtypes = [wintypes.HANDLE]
    resume.restype = ctypes.c_long
    status = resume(int(process._handle))
    if status < 0:
        raise OSError(f"Could not start process (NTSTATUS {status & 0xFFFFFFFF:#x}).")
