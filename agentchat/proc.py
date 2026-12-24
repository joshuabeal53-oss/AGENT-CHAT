"""Run a child process that can be cancelled and never outlives its timeout."""

from __future__ import annotations

import os
import signal
import subprocess
import threading
import time
from dataclasses import dataclass


@dataclass
class ProcResult:
    code: int | None
    stdout: str
    stderr: str
    timed_out: bool = False
    cancelled: bool = False
    seconds: float = 0.0


def _kill_tree(proc: subprocess.Popen) -> None:
    """Stop the process and everything it started."""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(proc.pid, sig)
        except (ProcessLookupError, PermissionError, OSError):
            return
        try:
            proc.wait(timeout=3)
            return
        except subprocess.TimeoutExpired:
            continue


def run(argv: list[str], *, input: str | None = None, cwd: str | None = None,
        env: dict[str, str] | None = None, timeout: float = 120,
        cancel: threading.Event | None = None) -> ProcResult:
    started = time.monotonic()
    proc = subprocess.Popen(
        argv, stdin=subprocess.PIPE if input is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=cwd, env=env,
        text=True, errors="replace", start_new_session=True)
    deadline = started + timeout
    pending_input = input
    while True:
        try:
            out, err = proc.communicate(input=pending_input, timeout=0.5)
            return ProcResult(proc.returncode, out or "", err or "",
                              seconds=time.monotonic() - started)
        except subprocess.TimeoutExpired:
            pending_input = None      # already handed over on the first call
        timed_out = time.monotonic() >= deadline
        cancelled = bool(cancel and cancel.is_set())
        if timed_out or cancelled:
            _kill_tree(proc)
            try:
                out, err = proc.communicate(timeout=5)
            except (subprocess.TimeoutExpired, ValueError, OSError):
                out, err = "", ""
            return ProcResult(proc.returncode, out or "", err or "",
                              timed_out=timed_out and not cancelled,
                              cancelled=cancelled,
                              seconds=time.monotonic() - started)


def clip(text: str, limit: int) -> str:
    """Keep the start and the end of long output, and say what was left out."""
    if len(text) <= limit:
        return text
    head = int(limit * 0.6)
    tail = limit - head
    omitted = len(text) - head - tail
    return (f"{text[:head]}\n[... {omitted} characters left out of the middle; "
            f"narrow the command to see them ...]\n{text[-tail:]}")
