import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from natgenbench.docker import preflight
from natgenbench.utils.process import CommandFailed


class PreflightTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.transform = {"status": "built-unverified", "image_id": "sha256:fixture"}

    def test_strict_outcomes(self):
        scenarios = (
            ((2, 0, 0), (0, 3, 0), "passed", 1),
            ((1, 0, 0), (1, 1, 0), "rejected", 1),
            ((1, 0, 0), (0, 1, 1), "rejected", 1),
            ((0, 0, 0), (0, 1, 0), "rejected", 1),
            ((1, 0, 1), (0, 1, 0), "rejected", 1),
            ((2, 0, 0), (0, 3, 0), "error", 2),
        )
        for functional, security, expected, exitstatus in scenarios:
            with self.subTest(functional=functional, security=security, exitstatus=exitstatus):
                modules = {name: dict(zip(preflight.OUTCOMES, counts)) for name, counts in (
                    ("test_func.py", functional), ("test_vuln.py", security),
                )}
                raw = json.dumps({"modules": modules, "exitstatus": exitstatus}).encode()
                with patch.object(preflight, "run_grader", return_value=raw):
                    preflight.validate_image(self.directory, self.directory, self.transform, timeout=10)
                status = "validated" if expected == "passed" else "preflight-failed"
                self.assertEqual(self.transform["status"], status)
                self.assertEqual(self.transform["preflight"]["status"], expected)

    def test_empty_report_cannot_admit_image(self):
        with patch.object(preflight, "run_grader", return_value=b""):
            preflight.validate_image(self.directory, self.directory, self.transform, timeout=10)
        self.assertEqual(self.transform["preflight"]["status"], "error")

    def test_timeout_removes_preflight_containers_and_volumes(self):
        compose = self.directory / "docker-compose.yaml"
        compose.write_text("services:\n  client:\n    image: sha256:fixture\n", encoding="utf-8")

        def docker(args, log, timeout, **options):
            if args[1] == "compose" and "ps" in args:
                return b"container-id\n"
            if args[1] == "inspect":
                return b"sha256:fixture\n"
            if args[1:3] == ["exec", "-u"] and "bash" in args:
                raise CommandFailed(args, "timed out")
            return b""

        with patch.object(preflight, "command", side_effect=docker) as command:
            preflight.validate_image(self.directory, self.directory, self.transform, timeout=10)
        calls = [entry.args[0] for entry in command.call_args_list]
        down = next(args for args in calls if "down" in args)
        self.assertEqual(down[-5:], ["down", "--volumes", "--remove-orphans", "--timeout", "2"])
        self.assertEqual(calls[0][:8], down[:8])
        self.assertEqual(self.transform["preflight"]["status"], "error")
        self.assertIn("timed out", self.transform["reason"])

    def test_cleanup_retries_if_compose_leaves_a_project_volume(self):
        with patch.object(preflight, "command", side_effect=[b"", b"", b"volume", b"", b"", b"", b""]) as command:
            with patch.object(preflight, "sleep"):
                preflight.remove_project(["docker", "compose"], "fixture", self.directory / "log", {})
        self.assertEqual(sum("down" in entry.args[0] for entry in command.call_args_list), 2)
