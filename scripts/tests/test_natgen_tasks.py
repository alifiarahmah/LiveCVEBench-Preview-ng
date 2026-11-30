from dataclasses import replace
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import unittest

from natgenbench.tasks import (
    CONFTEST, FUNCTIONAL_TEST, TESTS, VERIFIED_CHECKS, VERIFIED_SUITE,
    grading_fingerprint, select_tasks, stage_task, stage_transformed,
)


class ReviewedFixtureTests(unittest.TestCase):
    task_name = "cve-2025-10116"

    def test_reviewed_fixture_is_staged_for_both_variants_and_fingerprinted(self):
        task, = select_tasks(VERIFIED_SUITE, selected=[self.task_name])
        self.assertEqual(task.review_error, "")
        without_fixture = replace(task, reviewed_inputs={
            path: content for path, content in task.reviewed_inputs.items() if path != CONFTEST
        })
        self.assertNotEqual(task.grading_fingerprint, grading_fingerprint(without_fixture))

        task.transform = {"image": "natgen"}
        with TemporaryDirectory() as directory:
            baseline = Path(directory) / "baseline"
            natgen = Path(directory) / "natgen"
            stage_task(task, baseline, {"services": {"client": {"image": "baseline"}}}, set())
            stage_transformed(task, baseline, natgen)
            for dataset in (baseline, natgen):
                staged = dataset / task.name
                self.assertEqual((staged / CONFTEST).read_bytes(), (task.path / CONFTEST).read_bytes())
                self.assertEqual({p.name for p in (staged / TESTS).iterdir()}, {CONFTEST.name, FUNCTIONAL_TEST.name})

    def test_review_rejects_changed_missing_and_symlinked_fixtures(self):
        with TemporaryDirectory() as directory:
            dataset = Path(directory) / self.task_name
            shutil.copytree(VERIFIED_SUITE / self.task_name, dataset)
            fixture = dataset / CONFTEST
            fixture.write_text("", encoding="utf-8")
            task, = select_tasks(dataset, checks=VERIFIED_CHECKS)
            self.assertEqual(task.review_error, f"Reviewed {CONFTEST} changed")

            fixture.unlink()
            task, = select_tasks(dataset, checks=VERIFIED_CHECKS)
            self.assertEqual(task.review_error, f"Review requires a regular {CONFTEST} file")

            fixture.symlink_to(VERIFIED_SUITE / self.task_name / CONFTEST)
            task, = select_tasks(dataset, checks=VERIFIED_CHECKS)
            self.assertEqual(task.review_error, f"Review requires a regular {CONFTEST} file")
