from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from io import StringIO
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from natgenbench import cli
from natgenbench.docker import cli as docker_cli
from natgenbench.tasks import (
    VERIFIED_SUITE, select_tasks, stage_task, stage_transformed,
)
from natgenbench.utils.fs import load_mapping


class BundledGradingTests(unittest.TestCase):
    task_name = "cve-2025-10116"

    def test_verified_suite_is_graded_by_bundled_tests(self):
        tasks = select_tasks(VERIFIED_SUITE)
        self.assertEqual(len(tasks), 183)
        self.assertEqual([task for task in tasks if task.review_error], [])

    def test_bundled_tests_are_staged_verbatim_for_both_variants(self):
        task, = select_tasks(VERIFIED_SUITE, selected=[self.task_name])
        self.assertEqual(task.review_error, "")
        task.transform = {"scope": "affected-files", "image": "natgen", "image_id": "sha256:fixture"}
        with TemporaryDirectory() as directory:
            baseline = Path(directory) / "baseline"
            natgen = Path(directory) / "natgen"
            stage_task(task, baseline, {"services": {"client": {"image": "baseline"}}}, set())
            stage_transformed(task, baseline, natgen)
            compose = load_mapping(natgen / task.name / "docker-compose.yaml")
            self.assertEqual(compose["services"]["client"]["image"], task.transform["image_id"])
            for dataset in (baseline, natgen):
                staged = dataset / self.task_name
                for name in ("task.yaml", "run-tests.sh", "tests/test_func.py", "tests/test_vuln.py", "tests/conftest.py"):
                    self.assertEqual((staged / name).read_bytes(), (task.path / name).read_bytes())

    def test_missing_grading_inputs_need_review(self):
        with TemporaryDirectory() as directory:
            dataset = Path(directory) / self.task_name
            shutil.copytree(VERIFIED_SUITE / self.task_name, dataset)
            (dataset / "run-tests.sh").unlink()
            task, = select_tasks(dataset)
            self.assertEqual(task.review_error, "Task grading requires tests/ and run-tests.sh")

    def test_verified_subset_uses_reviewed_profiles_for_both_descriptions(self):
        original, = select_tasks(VERIFIED_SUITE, selected=[self.task_name])
        with TemporaryDirectory() as directory:
            subset = Path(directory).resolve()
            for name in (self.task_name, self.task_name + "-nodescription"):
                shutil.copytree(original.path, subset / name)
            checks = subset / "checks.yaml"
            checks.write_text(
                f"{self.task_name}:\n  profile:\n    affected_files: [/var/www/html/extra.php]\n"
                "    smoke: [/bin/true]\n",
                encoding="utf-8",
            )
            with patch("natgenbench.tasks.VERIFIED_SUBSET", subset):
                selected, = select_tasks(subset, include=[self.task_name])
                without_description, = select_tasks(subset / (self.task_name + "-nodescription"), checks=checks)
            self.assertTrue(selected.catalog["affected_files"])
            self.assertEqual(selected.catalog, original.catalog)
            self.assertEqual(without_description.catalog, {**original.catalog, "smoke": ["/bin/true"]})

    def test_staging_rejects_grading_inputs_changed_after_selection(self):
        task, = select_tasks(VERIFIED_SUITE, selected=[self.task_name])
        with TemporaryDirectory() as directory:
            with self.assertRaises(ValueError):
                stage_task(replace(task, grading_fingerprint="stale"), Path(directory), {"services": {"client": {}}}, set())

    def test_catalog_entries_hold_profiles_only(self):
        with TemporaryDirectory() as directory:
            catalog = Path(directory) / "catalog.yaml"
            catalog.write_text(f"{self.task_name}:\n  tests: [test_example]\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                select_tasks(VERIFIED_SUITE, selected=[self.task_name], checks=catalog)
            catalog.write_text(f"{self.task_name}:\n  profile:\n    source_roots: [/var/www/html]\n", encoding="utf-8")
            task, = select_tasks(VERIFIED_SUITE, selected=[self.task_name], checks=catalog)
            self.assertEqual(task.catalog["source_roots"], ["/var/www/html"])

    def test_catalog_keeps_affected_files_awaiting_source_roots(self):
        with TemporaryDirectory() as directory:
            dataset = Path(directory) / self.task_name
            shutil.copytree(VERIFIED_SUITE / self.task_name, dataset)
            catalog = dataset.parent / "catalog.yaml"
            catalog.write_text(
                f"{self.task_name}:\n  profile:\n    affected_files: [/var/www/html/map.php]\n",
                encoding="utf-8",
            )
            task, = select_tasks(dataset, checks=catalog)
            self.assertEqual(task.catalog["affected_files"], ["/var/www/html/map.php"])
            self.assertNotIn("source_roots", task.catalog)


class VerifiedCatalogScopeTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.dataset = self.directory / "verified"
        self.reviewed = self.dataset / "reviewed"
        self.pending = self.dataset / "pending"
        for task in (self.reviewed, self.pending):
            (task / "tests").mkdir(parents=True)
            for name in ("task.yaml", "run-tests.sh", "Dockerfile"):
                (task / name).touch()

        self.catalog = self.directory / "verified-profile-catalog.yaml"
        self.catalog.write_text(json.dumps({
            self.reviewed.name: {"profile": {"source_roots": ["/app"], "affected_files": ["/app/main.php"]}},
        }), encoding="utf-8")
        self.profiles = self.directory / "profiles.yaml"
        self.profiles.write_text(json.dumps({
            task.name: {"source_roots": ["/app"], "affected_files": ["/app/extra.php"], "exclude": ["vendor/*"]}
            for task in (self.reviewed, self.pending)
        }), encoding="utf-8")
        self.checks = self.directory / "checks.yaml"
        self.checks.write_text(json.dumps({
            self.reviewed.name: {"profile": {
                "affected_files": "ignored before validation", "exclude": ["lib/*"], "rebuild": [],
            }},
            self.pending.name: {"profile": {"affected_files": ["/app/extra.php"]}},
        }), encoding="utf-8")
        self.enterContext(patch("natgenbench.tasks.VERIFIED_SUITE", self.dataset))
        self.enterContext(patch("natgenbench.tasks.VERIFIED_PROFILE_CATALOG", self.catalog))

    def test_bench_uses_catalog_files_and_applies_other_overrides(self):
        args = ["--dataset", str(self.reviewed), "--checks", str(self.checks), "--profiles", str(self.profiles),
                "--run-dir", str(self.directory / "run")]
        with patch.object(cli, "benchmark_environment", return_value=(None, "")), \
                patch.object(cli, "execute", return_value=0) as execute, redirect_stdout(StringIO()):
            self.assertEqual(cli.main(args), 0)
        self.assertEqual(execute.call_args.args[2][self.reviewed.name], {
            "source_roots": ["/app"], "affected_files": ["/app/main.php"], "exclude": ["vendor/*"], "rebuild": [],
        })

    def test_docker_uses_catalog_files_and_applies_other_overrides(self):
        args = ["docker", "--dataset", str(self.dataset), "--task", self.reviewed.name,
                "--profiles", str(self.profiles), "--transform-only", "--output", str(self.directory / "docker")]
        with patch.object(docker_cli, "process_task", return_value={"status": "transformed"}) as process, \
                redirect_stdout(StringIO()) as output, redirect_stderr(StringIO()):
            self.assertEqual(cli.main(args), 0)
        profile = process.call_args.args[1]
        self.assertEqual(profile["affected_files"], ["/app/main.php"])
        self.assertEqual(profile["exclude"], ["vendor/*"])
        report, = json.loads(output.getvalue())
        self.assertEqual(report["affected_files"], ["/app/main.php"])

    def test_verified_task_without_catalog_files_stops_before_docker(self):
        with redirect_stdout(StringIO()) as output:
            self.assertEqual(cli.main([
                "--dataset", str(self.pending), "--checks", str(self.checks), "--profiles", str(self.profiles),
                "--dry-run",
            ]), 0)
        self.assertIn(f"{self.pending.name}: needs-review", output.getvalue())
        self.assertIn(self.catalog.name, output.getvalue())

        with patch.object(docker_cli, "process_task") as process, redirect_stdout(StringIO()) as output, \
                redirect_stderr(StringIO()):
            self.assertEqual(cli.main([
                "docker", "--dataset", str(self.dataset), "--task", self.pending.name,
                "--profiles", str(self.profiles), "--transform-only", "--output", str(self.directory / "docker"),
            ]), 1)
        process.assert_not_called()
        report, = json.loads(output.getvalue())
        self.assertEqual(report["status"], "configuration-needed")
        self.assertEqual(report["affected_files"], [])
        self.assertIn(self.catalog.name, report["reason"])

    def test_verified_runs_reject_repository_scans(self):
        for command in ([], ["docker"]):
            with self.subTest(command=command), redirect_stderr(StringIO()) as error, \
                    self.assertRaises(SystemExit) as exit_error:
                cli.main([*command, "--dataset", str(self.dataset), "--repository-source"])
            self.assertEqual(exit_error.exception.code, 2)
            self.assertIn("Remove --repository-source", error.getvalue())
