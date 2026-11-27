"""Subprocess execution with a persistent command log."""

import json
import subprocess


class ConfigurationNeeded(Exception):
    """A profile or task input is required to resolve the work."""


class CommandFailed(Exception):
    """A subprocess exited unsuccessfully or timed out."""

    def __init__(self, command, detail):
        self.detail = detail
        super().__init__(f"{command[0]} {command[1]}: {detail}")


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
