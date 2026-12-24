import sys
import time
from pathlib import Path

import pytest

from agent_cli.process import decode_output, run_process

# The child starts a grandchild that keeps appending to a file.
SPAWNER = """
import subprocess, sys, time
subprocess.Popen([sys.executable, "-c", '''
import time
while True:
    open("beat", "a").write("x"); time.sleep(0.05)
'''])
print("started", flush=True)
time.sleep(30)
"""


def _wait_for(path: Path) -> None:
    deadline = time.monotonic() + 10
    while not path.exists():
        assert time.monotonic() < deadline, "grandchild did not start"
        time.sleep(0.05)


def _assert_no_more_beats(path: Path) -> None:
    size = path.stat().st_size
    time.sleep(0.4)
    assert path.stat().st_size == size, "grandchild is still running"


def test_timeout_kills_descendants_and_returns_promptly(tmp_path: Path) -> None:
    started = time.monotonic()
    result = run_process([sys.executable, "-c", SPAWNER], cwd=tmp_path, timeout=3)

    assert result.stopped == "timeout"
    assert result.stdout == "started\n"
    assert time.monotonic() - started < 10
    _wait_for(tmp_path / "beat")
    _assert_no_more_beats(tmp_path / "beat")


def test_cancellation_kills_descendants(tmp_path: Path) -> None:
    beat = tmp_path / "beat"
    result = run_process(
        [sys.executable, "-c", SPAWNER],
        cwd=tmp_path,
        timeout=30,
        is_cancelled=beat.exists,
    )

    assert result.stopped == "cancelled"
    _assert_no_more_beats(beat)


def test_keyboard_interrupt_stops_the_process(tmp_path: Path) -> None:
    beat = tmp_path / "beat"

    def interrupt() -> bool:
        if beat.exists():
            raise KeyboardInterrupt
        return False

    with pytest.raises(KeyboardInterrupt):
        run_process(
            [sys.executable, "-c", SPAWNER],
            cwd=tmp_path,
            timeout=30,
            is_cancelled=interrupt,
        )
    _assert_no_more_beats(beat)


def test_output_is_utf8_and_exit_code_is_kept(tmp_path: Path) -> None:
    code = (
        "import sys; sys.stdout.buffer.write('\u2713 \u201d ok\\n'.encode()); sys.exit(3)"
    )
    result = run_process([sys.executable, "-c", code], cwd=tmp_path, timeout=20)

    assert (result.returncode, result.stdout) == (3, "\u2713 \u201d ok\n")


def test_input_bytes_reach_the_child(tmp_path: Path) -> None:
    code = "import sys; print(sys.stdin.read().upper())"
    result = run_process(
        [sys.executable, "-c", code], cwd=tmp_path, timeout=20, input_bytes=b"hi"
    )
    assert result.stdout == "HI\n"


def test_undecodable_output_never_raises() -> None:
    assert isinstance(decode_output(b"caf\xe9 \x9d\xff"), str)
