from dataclasses import replace
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from natgenbench.tasks import (
    VERIFIED_SUITE, select_tasks, stage_task, stage_transformed,
)


class BundledGradingTests(unittest.TestCase):
    task_name = "cve-2025-10116"

    def test_verified_suite_is_graded_by_bundled_tests(self):
        tasks = select_tasks(VERIFIED_SUITE)
        self.assertEqual(len(tasks), 183)
        self.assertEqual([task for task in tasks if task.review_error], [])

    def test_bundled_tests_are_staged_verbatim_for_both_variants(self):
        task, = select_tasks(VERIFIED_SUITE, selected=[self.task_name])
        self.assertEqual(task.review_error, "")
        task.transform = {"image": "natgen"}
        with TemporaryDirectory() as directory:
            baseline = Path(directory) / "baseline"
            natgen = Path(directory) / "natgen"
            stage_task(task, baseline, {"services": {"client": {"image": "baseline"}}}, set())
            stage_transformed(task, baseline, natgen)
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
            with patch("natgenbench.tasks.VERIFIED_SUBSET", subset):
                selected, = select_tasks(subset, include=[self.task_name])
                incomplete, = select_tasks(subset / (self.task_name + "-nodescription"))
            self.assertTrue(selected.catalog["affected_files"])
            self.assertEqual(selected.catalog, original.catalog)
            self.assertEqual(incomplete.catalog, original.catalog)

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
            catalog = Path(directory) / "catalog.yaml"
            catalog.write_text(
                f"{self.task_name}:\n  profile:\n    affected_files: [/var/www/html/map.php]\n",
                encoding="utf-8",
            )
            task, = select_tasks(VERIFIED_SUITE, selected=[self.task_name], checks=catalog)
            self.assertEqual(task.catalog["affected_files"], ["/var/www/html/map.php"])
            self.assertNotIn("source_roots", task.catalog)
