"""Subprocess execution with a persistent command log."""

import codecs
from contextlib import suppress
import errno
import json
import os
import select
from signal import SIGINT, SIGKILL
import subprocess
import sys
import termios
from time import monotonic


class ConfigurationNeeded(Exception):
    """A profile or task input is required to resolve the work."""


class CommandFailed(Exception):
    """A subprocess exited unsuccessfully or timed out."""

    def __init__(self, command, detail):
        self.detail = detail
        super().__init__(f"{command[0]} {command[1]}: {detail}")


def _copy_output(source, log, decoder, terminal, deadline=None):
    while True:
        if deadline is not None:
            remaining = deadline - monotonic()
            if remaining <= 0 or not select.select([source], [], [], remaining)[0]:
                break
        try:
            chunk = source.read(65536)
        except OSError as error:
            if terminal and error.errno == errno.EIO:
                break
            raise
        if not chunk:
            break
        log.write(chunk)
        log.flush()
        sys.stdout.write(decoder.decode(chunk))
        sys.stdout.flush()
    sys.stdout.write(decoder.decode(b"", final=True))
    sys.stdout.flush()


def stream_command(args, log, *, env):
    terminal = sys.stdout.isatty()
    decoder = codecs.getincrementaldecoder(sys.stdout.encoding or "utf-8")(errors="replace")
    reader, writer = os.openpty() if terminal else os.pipe()
    with os.fdopen(reader, "rb", buffering=0) as source:
        with os.fdopen(writer, "wb") as sink:
            if terminal:
                size = os.get_terminal_size(sys.stdout.fileno())
                termios.tcsetwinsize(writer, (size.lines or 24, size.columns or 80))
                attrs = termios.tcgetattr(writer)
                attrs[1] &= ~termios.OPOST
                termios.tcsetattr(writer, termios.TCSANOW, attrs)
            process = subprocess.Popen(
                args, stdout=sink, stderr=subprocess.STDOUT, start_new_session=True,
                env={**env, "PYTHONUNBUFFERED": "1"},
            )
        try:
            _copy_output(source, log, decoder, terminal)
            return process.wait()
        except KeyboardInterrupt:
            with suppress(ProcessLookupError):
                os.killpg(process.pid, SIGINT)
            deadline = monotonic() + 5
            _copy_output(source, log, decoder, terminal, deadline)
            with suppress(subprocess.TimeoutExpired):
                process.wait(timeout=max(0, deadline - monotonic()))
            raise
        finally:
            if process.poll() is None:
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, SIGKILL)
                process.wait()


def command(args, log, timeout, *, stdout_file=None, allow_missing=False, env=None):
    """Run args, appending the command and its output to log."""
    with log.open("ab") as output:
        output.write(f"$ {json.dumps(args)}\n".encode())
        output.flush()
        try:
            result = subprocess.run(
                args, stdout=stdout_file if stdout_file is not None else subprocess.PIPE,
                stderr=subprocess.PIPE, timeout=timeout, check=False, env=env,
            )
        except subprocess.TimeoutExpired as error:
            output.write((error.stderr or b"") + b"\nTimed out\n")
            raise CommandFailed(args, f"timed out after {timeout}s") from error
        if result.stdout is not None:
            output.write(result.stdout)
        output.write(result.stderr)
    if result.returncode:
        detail = result.stderr.decode(errors="replace").strip()
        if allow_missing and "could not find the file" in detail.lower():
            return None
        raise CommandFailed(args, detail or f"exit {result.returncode}")
    return result.stdout if result.stdout is not None else b""
