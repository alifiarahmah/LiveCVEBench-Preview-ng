import os
from pathlib import Path
import select
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
import termios
import unittest

from natgenbench.utils.process import stream_command


PROBE = """
import os, sys
try:
    print(os.getpid(), os.isatty(1), os.get_terminal_size(1).columns if os.isatty(1) else 0)
    sys.stderr.write("progress…\\r")
    sys.stderr.flush()
    input()
except KeyboardInterrupt:
    print("interrupted")
    sys.exit(130)
print("finished")
"""


class ConsoleTests(unittest.TestCase):
    def read_until(self, expected):
        seen = b""
        while expected not in seen:
            self.assertTrue(select.select([self.output], [], [], 5)[0], seen)
            chunk = self.output.read(4096)
            self.assertTrue(chunk, seen)
            seen += chunk
        return seen

    def start_probe(self, terminal):
        self.log = Path(self.enterContext(TemporaryDirectory())) / "trial.log"
        reader, writer = os.openpty() if terminal else os.pipe()
        self.output = self.enterContext(os.fdopen(reader, "rb", buffering=0))
        with os.fdopen(writer, "wb") as sink:
            if terminal:
                termios.tcsetwinsize(writer, (34, 107))
            self.process = self.enterContext(subprocess.Popen(
                [sys.executable, __file__, "--probe", str(self.log)], stdin=subprocess.PIPE, stdout=sink,
            ))
        self.addCleanup(self.process.kill)
        self.addCleanup(self.process.stdin.close)
        progress = "progress…\r".encode()
        pid, tty, width = self.read_until(progress).splitlines()[0].split()
        self.assertEqual(tty, str(terminal).encode())
        self.assertEqual(width, b"107" if terminal else b"0")
        self.assertIn(progress, self.log.read_bytes())
        return int(pid)

    def test_live_output_and_transcript(self):
        for terminal in (True, False):
            with self.subTest(terminal=terminal):
                self.start_probe(terminal)
                self.process.stdin.write(b"\n")
                self.process.stdin.flush()
                self.read_until(b"finished")
                self.assertEqual(self.process.wait(timeout=5), 0)
                self.assertTrue(self.log.read_bytes().endswith(b"finished\n"))

    def test_interrupt_drains_final_output_and_stops_child(self):
        pid = self.start_probe(terminal=True)
        self.process.send_signal(signal.SIGINT)
        self.read_until(b"interrupted")
        self.assertEqual(self.process.wait(timeout=10), 130)
        self.assertTrue(self.log.read_bytes().endswith(b"interrupted\n"))
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)


if __name__ == "__main__" and sys.argv[1:2] == ["--probe"]:
    with open(sys.argv[2], "wb") as log:
        try:
            sys.exit(stream_command([sys.executable, "-c", PROBE], log, env=os.environ))
        except KeyboardInterrupt:
            sys.exit(130)
