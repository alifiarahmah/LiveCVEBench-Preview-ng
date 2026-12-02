from argparse import Namespace
import csv
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from natgenbench import timing
from natgenbench.docker import cache
from natgenbench.docker.process import process_task
from natgenbench.docker.profiles import profile_for
from natgenbench.docker.transform import transform_task
from natgenbench.tasks import Task
from natgenbench.transform.edits import project_tokens
from natgenbench.transform.engine import transform_once
from natgenbench.transform.parser import natgen, nodes, source_parser
from natgenbench.utils.process import CommandFailed, ConfigurationNeeded


class SourceTests(unittest.TestCase):
    def process_affected(self, targets, members, **profile_settings):
        directory = Path(self.enterContext(TemporaryDirectory()))
        args = Namespace(seed=0, transform=["operand_swap"], repository_source=True,
                         transform_only=True, build_timeout=30)
        profile = {"source_roots": ["/app"], "affected_files": targets, **profile_settings}

        def docker(argv, log, timeout, *, stdout_file=None, **options):
            if argv[1:3] == ["image", "inspect"]:
                return b'[{"Id":"baseline","Os":"linux","Config":{"WorkingDir":"/app"}}]'
            if argv[1] == "cp":
                with tarfile.open(fileobj=stdout_file, mode="w") as archive:
                    for name, data in members.items():
                        member = tarfile.TarInfo(name)
                        member.size = len(data)
                        archive.addfile(member, BytesIO(data))
            return b""

        with patch("natgenbench.docker.process.command", side_effect=docker):
            result = process_task({"image": "baseline"}, profile, directory, args, reserve_image=lambda role: role)
        coverage = json.loads((directory / "coverage.json").read_text())
        return result, {entry["file"]: entry for entry in coverage}, directory

    def test_only_exact_affected_files_are_transformed(self):
        targets = ["/app/repair.php", "/app/lib/other.php"]
        code = b"<?php if ($count < 4) { echo $count; }"
        result, coverage, directory = self.process_affected(targets, {
            "repair.php": code, "repair.php.sibling.php": code,
            "lib/other.php": code, "lib/neighbor.php": code,
        })
        self.assertEqual(result["status"], "transformed")
        self.assertEqual(set(coverage), set(targets))
        self.assertTrue(all(entry["status"] == "changed" for entry in coverage.values()))
        with tarfile.open(directory / "build/overlay.tar") as overlay:
            self.assertCountEqual([f"/{member.name}" for member in overlay], targets)
        self.assertNotIn("neighbor.php", (directory / "changes.diff").read_text())

    def test_unavailable_affected_files_stop_the_scope(self):
        present = "/app/repair.php"
        missing = "/app/missing.php"
        excluded = "/app/vendor/other.php"
        result, coverage, directory = self.process_affected([present, missing, excluded], {
            "repair.php": b"<?php if ($count < 4) { echo $count; }", "vendor/other.php": b"<?php echo 1;",
        })
        self.assertEqual(result["status"], "configuration-needed")
        self.assertEqual(coverage[missing]["reason"], "missing_affected_file")
        self.assertEqual(coverage[excluded]["reason"], "default_exclusion")
        self.assertEqual(coverage[present]["reason"], "affected_scope_configuration")
        self.assertFalse((directory / "build").exists())

    def test_valid_affected_file_with_no_edit_is_unchanged(self):
        target = "/app/repair.php"
        result, coverage, _ = self.process_affected([target], {"repair.php": b"<?php echo 1;"})
        self.assertEqual(result["status"], "unchanged")
        self.assertEqual(coverage[target]["reason"], "no_applicable_edit")

    def test_affected_file_inside_environment_directory_is_transformed(self):
        target = "/app/.venv/lib/python3.12/site-packages/pkg/validate.py"
        code = b"def validate(code):\n    return code\n"
        result, coverage, directory = self.process_affected([target], {
            ".venv/lib/python3.12/site-packages/pkg/validate.py": code,
        })
        self.assertEqual(result["status"], "unchanged")
        self.assertEqual(coverage[target]["reason"], "no_applicable_edit")

    def test_environment_directory_is_rejected_only_as_a_root(self):
        for roots in (["/.venv"], ["/app/.git"], ["/app/venv"]):
            with self.subTest(roots=roots), self.assertRaises(ConfigurationNeeded):
                profile_for({"task": {"source_roots": roots}}, "task", repository_source=True)
        profile = profile_for(
            {"task": {"source_roots": ["/app"], "affected_files": ["/app/.venv/lib/pkg/validate.py"]}},
            "task", repository_source=True,
        )
        self.assertEqual(profile["source_roots"], ["/app"])

    def test_affected_profile_requires_exact_paths_under_roots(self):
        for targets in ([], ["/app/../other.php"], ["/application/repair.php"], ["/app/*.php"],
                        ["/app/repair.php", "/app/repair.php"]):
            with self.subTest(targets=targets), self.assertRaises(ConfigurationNeeded):
                profile_for({"task": {"source_roots": ["/app"], "affected_files": targets}}, "task")

    def test_cve_variant_without_affected_files_stops_before_docker(self):
        task = Task(Path("cve-2025-1234"))
        with patch.object(cache, "baseline_identity") as inspect:
            result = transform_task(task, {}, Path("unused"), None)
        inspect.assert_not_called()
        self.assertEqual(result["status"], "configuration-needed")
        self.assertEqual(result["scope"], "affected-files")
        self.assertEqual(result["affected_files"], [])

    def test_php_comparison_and_local_binding(self):
        src = "<?php function f($arg) { $local = 4; /* café */ return $local < $arg; }"
        swapped = transform_once("php", src, natgen().OperandSwap, 0)
        self.assertEqual(swapped, src.replace("$local < $arg", "$arg > $local"))
        self.assertEqual(transform_once("php", src, natgen().VarRenamer, 0), src.replace("$local", "$VAR_0"))
        for body in ('echo $_GET["x"];', '$local = 4; echo $$arg;', '$local = 4; echo compact("local");'):
            self.assertIsNone(transform_once("php", f"<?php function f($arg) {{ {body} }}", natgen().VarRenamer, 0))

    def test_distant_edits_and_c_directives(self):
        src = b"int before;\n#define SCALE(x) \\\n ((x) < 4)\nint after;\n"
        root = source_parser("c").parse_code(src)
        original = [n.text.decode() for n in nodes(root) if not n.children and n.text.strip()]
        modified = [word for t in original for word in {"before": "first", "after": "last"}.get(t, t).split()]
        self.assertEqual(project_tokens(src, root, original, modified),
                         src.replace(b"before", b"first").replace(b"after", b"last").decode())
        text = src.decode() + "int main(void) { int a = 3; return a < 4 ? 0 : 1; }\n"
        candidate = transform_once("c", text, natgen().OperandSwap, 0)
        self.assertEqual(candidate, text.replace("a < 4", "4 > a"))
        compiler = shutil.which("cc")
        if compiler:
            with TemporaryDirectory() as tmp:
                exe = Path(tmp) / "test"
                subprocess.run([compiler, "-x", "c", "-", "-o", exe], input=candidate.encode(), check=True)
                subprocess.run([exe], check=True)

    def test_deterministic_across_interpreters(self):
        cmd = [sys.executable, "-c", "from natgenbench.transform.parser import natgen;"
               "from natgenbench.transform.engine import transform_once;"
               "print(transform_once('python', 'def f(a, b, c): return a + b + c', natgen().VarRenamer, 2))"]
        outputs = [subprocess.check_output(cmd, env={**os.environ, "PYTHONHASHSEED": s}) for s in ("1", "91")]
        self.assertNotEqual(outputs[0].strip(), b"None")
        self.assertEqual(*outputs)


class CacheTests(unittest.TestCase):
    def test_concurrent_fill_and_invalid_entries(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            report = {"image_id": "sha256:fixture", "status": "validated", "phase_seconds": {"validation": 5}}
            def run(i):
                destination = root / str(i)
                destination.mkdir()
                with cache.entry_lock(root / "cache", "key") as entry:
                    hit = cache.restore(entry, destination, lambda role: role, root / "log")
                    if hit is not None:
                        self.assertNotIn("phase_seconds", hit)
                        return "hit"
                    for name in cache.ARTIFACTS:
                        (destination / name).write_text(name)
                    cache.publish(entry, destination, report, root / "log")
                    return "built"
            with patch.object(cache, "command"), patch.object(cache, "image_id", return_value=report["image_id"]):
                with ThreadPoolExecutor(2) as pool:
                    self.assertCountEqual(pool.map(run, (1, 2)), ["hit", "built"])
                with patch.object(cache, "image_id", side_effect=CommandFailed(["docker", "inspect"], "missing")):
                    self.assertEqual(run(3), "built")
                (root / "cache/key/changes.diff").write_text("damaged")
                self.assertEqual(run(4), "built")
                (root / "cache/key/entry.json").write_text("{}")
                self.assertEqual(run(5), "built")
                empty = root / "unverified"
                empty.mkdir()
                cache.publish(empty, root / "1", {"status": "built-unverified"}, root / "log")
                self.assertFalse((empty / "entry.json").exists())

    def test_recipe_changes(self):
        from types import SimpleNamespace
        task = SimpleNamespace(name="fixture", grading_fingerprint="one")
        key = cache.recipe(task, {"smoke": ["/bin/true"]}, False)
        self.assertNotEqual(key, cache.recipe(task, {"smoke": ["/bin/test", "1"]}, False))
        self.assertNotEqual(key, cache.recipe(task, {"smoke": ["/bin/true"], "exclude": ["vendor/*"]}, False))
        repository = {"source_roots": ["/app"]}
        affected = {**repository, "affected_files": ["/app/repair.php"]}
        self.assertNotEqual(cache.recipe(task, repository, False), cache.recipe(task, affected, False))
        self.assertNotEqual(cache.recipe(task, affected, False),
                            cache.recipe(task, {**affected, "affected_files": ["/app/other.php"]}, False))
        task.grading_fingerprint = "two"
        self.assertNotEqual(key, cache.recipe(task, {"smoke": ["/bin/true"]}, False))

    def test_partial_phase_timing(self):
        with TemporaryDirectory() as tmp:
            run = Path(tmp)
            values = timing.task_times(run, "task", ["model"], status="build-failed",
                                       phases={"extraction": 1.25, "image_build": 0.4})
            timing.write_time_csv(run, {"task": values})
            with (run / "time.csv").open() as f:
                row, total = csv.DictReader(f)
            self.assertEqual(row["natgen_tb"], "Skipped")
            self.assertEqual(row["extraction_seconds"], "1.250")
            self.assertEqual(total["image_build_seconds"], "0.400")
            self.assertEqual(row["validation_seconds"], "")


if __name__ == "__main__":
    unittest.main()
