import csv
from contextlib import nullcontext, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from signal import SIGINT
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import call, patch

from natgenbench import cli, layout, runner
from natgenbench.config import MODELS, ROOT
from natgenbench.docker import images
from natgenbench.tasks import Task


class RunnerTests(unittest.TestCase):
    def setUp(self):
        self.run = Path(self.enterContext(TemporaryDirectory()))
        self.task = Task(self.run / "inventory", grading_fingerprint="inventory")
        self.model = next(iter(MODELS))
        self.stdout = self.enterContext(redirect_stdout(StringIO()))
        self.stderr = self.enterContext(redirect_stderr(StringIO()))
        self.enterContext(patch.object(runner, "docker_health"))
        self.enterContext(patch.object(runner, "ensure_test_tools"))
        self.enterContext(patch.object(runner, "task_image_scope", return_value=nullcontext()))
        self.enterContext(patch.object(runner, "prepare_task", side_effect=self.prepare_task))
        self.enterContext(patch.object(runner, "stage_task", side_effect=lambda task, path, *_: path.mkdir(parents=True)))
        self.enterContext(patch.object(
            runner, "stage_transformed", side_effect=lambda task, source, path: path.mkdir(parents=True)
        ))
        self.enterContext(patch.object(runner, "transform_task", side_effect=lambda *args, **kwargs: {
            "status": "validated",
        }))

    @staticmethod
    def prepare_task(task, *args):
        task.baseline_image = "inventory"
        task.baseline_id = "inventory-image"
        return {}, []

    def test_retries_incomplete_task_and_reuses_completed_checkpoint(self):
        checkpoint = layout.checkpoint(self.run, self.task.name)
        checkpoint.parent.mkdir(parents=True)
        runner.write_json_atomic(checkpoint, {
            "task_path": str(self.task.path),
            "grading_fingerprint": self.task.grading_fingerprint,
            "variant_recipe": runner.cache.recipe(self.task, {}, False),
            "baseline_image": "inventory",
            "baseline_id": "inventory-image",
            "baseline": {self.model: "missing_result"},
            "natgen": {self.model: "passed"},
            "transform": {"status": "validated"},
        })
        failed = runner.BenchRun({self.task.name: "failed"})
        missing = runner.BenchRun({self.task.name: "missing_result"})
        passed = runner.BenchRun({self.task.name: "passed"})
        with patch.object(runner, "benchmark", side_effect=[failed, missing, failed, passed]) as benchmark:
            self.assertEqual(runner.execute(None, [self.task], {}, self.run, "", models=[self.model]), 1)
            self.assertFalse(checkpoint.exists())
            self.task = Task(self.task.path, grading_fingerprint=self.task.grading_fingerprint)
            self.assertEqual(runner.execute(None, [self.task], {}, self.run, "", models=[self.model]), 0)
            self.assertTrue(checkpoint.is_file())
            self.task = Task(self.task.path, grading_fingerprint=self.task.grading_fingerprint)
            self.assertEqual(runner.execute(None, [self.task], {}, self.run, "", models=[self.model]), 0)
            self.assertEqual(benchmark.call_count, 4)

    def test_builds_shared_test_tools_only_when_missing(self):
        log = layout.docker_log(self.run)
        with patch.object(images, "command", side_effect=[b"", b"", b"image-id\n"]) as docker:
            images.ensure_test_tools(log)
            images.ensure_test_tools(log)
        image = "livecvebench/test-tools:1"
        lookup = call(["docker", "image", "ls", "--quiet", "--filter", f"reference={image}"], log, 30)
        self.assertEqual(docker.call_args_list, [
            lookup,
            call(["docker", "build", "--tag", image, str(ROOT / "tools/test-tools")], log, 1800),
            lookup,
        ])

    def test_checkpoint_accepts_intentionally_omitted_stages(self):
        record = {"transform": {"status": "unchanged"}, "baseline": {self.model: "passed"}, "natgen": {}}
        self.assertTrue(runner.checkpoint_complete(record, [self.model], True))
        record = {"transform": {"status": "validated"}, "baseline": {}, "natgen": {self.model: "passed"}}
        self.assertTrue(runner.checkpoint_complete(record, [self.model], False))
        self.assertFalse(runner.checkpoint_complete(record, [self.model], True))

    def test_affected_no_edit_completes_with_baseline_only(self):
        with patch.object(runner, "transform_task", return_value={
            "scope": "affected-files", "status": "unchanged", "reason": "No applicable source change",
        }), patch.object(runner, "benchmark", return_value=runner.BenchRun({self.task.name: "passed"})) as trial:
            self.assertEqual(runner.execute(None, [self.task], {}, self.run, "", models=[self.model]), 0)
            trial.assert_called_once()
        with layout.results_csv(self.run).open(newline="") as report:
            row, = csv.DictReader(report)
        self.assertEqual(row["baseline"], "passed")
        self.assertEqual(row["natgen"], "not_run")
        self.assertEqual(row["comparison"], "skipped")
        self.assertEqual(row["natgen_status"], "unchanged")

    def test_cached_affected_variant_requires_preflight_before_trial(self):
        image = "sha256:fixture"
        transform = {"scope": "affected-files", "status": "built-unverified", "image_id": image, "variant_cache": "hit"}
        profiles = {self.task.name: {"affected_files": ["/app/main.py"]}}
        events = []

        def validate(staged, directory, report, timeout):
            events.append("preflight")
            report.update(status="validated", preflight={"status": "passed", "image_id": image})

        def trial(tb, stage, *args, **kwargs):
            events.append(stage)
            return runner.BenchRun({self.task.name: "passed"})

        with patch.object(runner, "transform_task", return_value=transform), patch.object(
            runner, "missing_modules", return_value=[]
        ), patch.object(runner, "validate_image", side_effect=validate), patch.object(runner, "benchmark", side_effect=trial):
            self.assertEqual(runner.execute(None, [self.task], profiles, self.run, "", models=[self.model]), 0)
        self.assertEqual(events, ["baseline", "preflight", "natgen"])
        record = runner.load_done(layout.checkpoint(self.run, self.task.name))
        record["transform"]["preflight"]["image_id"] = "sha256:other"
        self.assertFalse(runner.checkpoint_complete(record, [self.model], True))

    def test_rejected_variant_keeps_baseline_and_skips_natgen(self):
        transform = {"scope": "affected-files", "status": "built-unverified", "image_id": "sha256:fixture"}
        profiles = {self.task.name: {"affected_files": ["/app/main.py"]}}

        def reject(staged, directory, report, timeout):
            report.update(status="preflight-failed", reason="Unexpected grader outcome")

        with patch.object(runner, "transform_task", return_value=transform), patch.object(
            runner, "missing_modules", return_value=[]
        ), patch.object(runner, "validate_image", side_effect=reject), patch.object(
            runner, "benchmark", return_value=runner.BenchRun({self.task.name: "passed"})
        ) as trial:
            self.assertEqual(runner.execute(None, [self.task], profiles, self.run, "", models=[self.model]), 1)
        trial.assert_called_once()
        self.assertEqual(trial.call_args.args[1], "baseline")
        self.assertFalse(layout.checkpoint(self.run, self.task.name).exists())
        with layout.results_csv(self.run).open(newline="") as report:
            row, = csv.DictReader(report)
        self.assertEqual((row["baseline"], row["natgen"], row["natgen_status"]), ("passed", "not_run", "preflight-failed"))

    def test_affected_configuration_error_is_retryable(self):
        with patch.object(runner, "transform_task", return_value={
            "scope": "affected-files", "status": "configuration-needed", "reason": "Missing affected file",
        }), patch.object(runner, "benchmark", return_value=runner.BenchRun({self.task.name: "passed"})):
            self.assertEqual(runner.execute(None, [self.task], {}, self.run, "", models=[self.model]), 1)
        self.assertFalse(layout.checkpoint(self.run, self.task.name).exists())

    def test_cve_selection_requires_reviewed_affected_files(self):
        reviewed = Task(self.run / "cve-2025-1234", catalog={
            "source_roots": ["/app"], "affected_files": ["/app/repair.php"],
        })
        pending = Task(self.run / "cve-2025-5678")
        args = ["--dataset", str(self.run), "--dry-run"]
        with patch.object(cli, "select_tasks", return_value=[reviewed, pending]), redirect_stdout(StringIO()) as out:
            self.assertEqual(cli.main(args), 0)
            self.assertIn("Selected: 2. Runnable: 1. Needs review: 1.", out.getvalue())
            self.assertIn("cve-2025-5678: needs-review", out.getvalue())
            with self.assertRaises(SystemExit) as error:
                cli.main([*args, "--repository-source"])
            self.assertEqual(error.exception.code, 2)
        self.assertIn("CVE tasks require reviewed affected_files", self.stderr.getvalue())

    def test_custom_models_have_distinct_trials_and_timings(self):
        models = ["openrouter/example/shared:free", "openrouter/another/shared:free"]

        def complete_trial(command, log, **kwargs):
            model = command[command.index("--model") + 1]
            output = Path(command[command.index("--output-path") + 1])
            run_id = command[command.index("--run-id") + 1]
            directory = output / run_id
            trial = directory / self.task.name / f"{self.task.name}.1-of-1.{run_id}"
            trial.mkdir(parents=True)
            metadata = {
                "start_time": "2026-01-01T00:00:00+00:00",
                "end_time": f"2026-01-01T00:00:0{models.index(model) + 1}+00:00",
                "dataset_size": 1, "task_ids": [self.task.name],
            }
            results = {"results": [{
                "task_id": self.task.name, "trial_name": f"{self.task.name}.1-of-1.{run_id}",
                "is_resolved": True, "parser_results": {"test": "passed"},
            }]}
            runner.write_json_atomic(directory / "results.json", results)
            runner.write_json_atomic(directory / "run_metadata.json", metadata)
            runner.write_json_atomic(trial / "results.json", results)
            runner.write_json_atomic(trial / "run_metadata.json", metadata)
            return 0

        args = ["--dataset", str(self.task.path), "--run-dir", str(self.run), "--repository-source",
                "--docker-prefix", "test", "--model", models[0].removeprefix("openrouter/"),
                "--model", models[0], "--model", models[1]]
        with patch.object(cli, "select_tasks", return_value=[self.task]), patch.object(
            cli, "benchmark_environment", return_value=(Path("tb"), "")
        ), patch.object(runner, "stream_command", side_effect=complete_trial) as stream:
            self.assertEqual(cli.main(args), 0)
        self.assertEqual(stream.call_count, 4)
        for model in models:
            for stage in ("baseline", "natgen"):
                self.assertIn(f"{self.task.name} · {stage} · {model}", self.stdout.getvalue())
        self.assertNotIn("missing or errored", self.stdout.getvalue())
        self.assertNotIn("# Baseline vs. NatGen", self.stdout.getvalue())
        self.assertIn("# Baseline vs. NatGen", layout.summary(self.run).read_text())
        with layout.results_csv(self.run).open(newline="") as report:
            rows = list(csv.DictReader(report))
        self.assertEqual([row["model"] for row in rows], models)
        self.assertTrue(all(row["matched"] == "True" for row in rows))
        with layout.time_csv(self.run).open(newline="") as report:
            timings = {row["model"]: row for row in csv.DictReader(report) if row["task"] == self.task.name}
        self.assertEqual([timings[model]["baseline_tb"] for model in models], ["0:00:01", "0:00:02"])
        self.assertEqual([timings[model]["natgen_tb"] for model in models], ["0:00:01", "0:00:02"])

    def test_skipped_run_prints_review_reason_and_report_path(self):
        self.task.review_error = "Missing grading inputs"
        with patch.object(cli, "select_tasks", return_value=[self.task]):
            code = cli.main(["--dataset", str(self.run), "--run-dir", str(self.run), "--skip-baseline"])
        self.assertEqual(code, 1)
        self.assertIn("inventory: Missing grading inputs", self.stderr.getvalue())
        self.assertIn(str(layout.summary(self.run)), self.stdout.getvalue())
        self.assertNotIn("# NatGen only", self.stdout.getvalue())
        self.assertIn("# NatGen only", layout.summary(self.run).read_text())

    def test_interrupt_reports_active_trial_and_keeps_pending_trials_distinct(self):
        cases = (("baseline", "Baseline", None), ("baseline", "Baseline", -SIGINT), ("natgen", "NatGen", 130))
        for stage, label, returncode in cases:
            with self.subTest(stage=stage, returncode=returncode):
                with TemporaryDirectory(dir=self.run) as directory:
                    run = Path(directory)
                    task = Task(self.task.path)
                    with patch.object(cli, "select_tasks", return_value=[task]), patch.object(
                        cli, "benchmark_environment", return_value=(Path("tb"), "")
                    ), patch.object(
                        runner, "stream_command", return_value=returncode,
                        side_effect=KeyboardInterrupt if returncode is None else None,
                    ) as subprocess_run:
                        args = ["--dataset", str(task.path), "--run-dir", str(run), "--repository-source"]
                        if stage == "natgen":
                            args.append("--skip-baseline")
                        self.assertEqual(cli.main(args), 130)
                    subprocess_run.assert_called_once()
                    self.assertIn("Benchmark interrupted.", self.stderr.getvalue())
                    summary = layout.summary(run).read_text()
                    self.assertIn("Run interrupted. Results are partial.", summary)
                    self.assertEqual("NatGen manifest]" in summary, stage == "natgen")
                    self.assertFalse(layout.checkpoint(run, task.name).exists())
                    with layout.results_csv(run).open(newline="") as report:
                        active, pending = csv.DictReader(report)
                    self.assertEqual(active[stage], "interrupted")
                    self.assertIn(f"{label} interrupted", active["reason"])
                    self.assertEqual(pending[stage], "not_run")
