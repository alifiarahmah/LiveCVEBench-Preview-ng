import csv
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import yaml

from natgenbench.descriptions import build, GENERIC, TMUX_NOTE
from natgenbench.report.descriptions import write_report


class DescriptionTests(unittest.TestCase):
    def test_generate_refresh_and_protect_edits(self):
        with TemporaryDirectory() as directory:
            dataset = Path(directory) / "dataset"
            source = dataset / "cve-2025-1000"
            (source / "tests").mkdir(parents=True)
            (source / "tests/test_behavior.py").write_text("def test_addition(): assert 1 + 1 == 2\n")
            (source / "run-tests.sh").write_text("pytest -rA\n")
            spec = {"difficulty": "easy", "instruction": f"Correct addition.\n{TMUX_NOTE}."}
            (source / "task.yaml").write_text(yaml.safe_dump(spec))
            services = {"client": {"image": "${T_BENCH_TASK_DOCKER_CLIENT_IMAGE_NAME}",
                                   "container_name": "${T_BENCH_TASK_DOCKER_CLIENT_CONTAINER_NAME}"}}
            (source / "docker-compose.yaml").write_text(yaml.safe_dump({"services": services}))
            build(dataset)
            target = dataset / "cve-2025-1000-nodescription"
            self.assertEqual(yaml.safe_load((source / "task.yaml").read_text()), spec)
            self.assertEqual(yaml.safe_load((target / "task.yaml").read_text()),
                             {**spec, "instruction": f"{GENERIC}\n\n{TMUX_NOTE}."})
            client = yaml.safe_load((target / "docker-compose.yaml").read_text())["services"]["client"]
            self.assertEqual(client, {**services["client"], "image": "tb__cve-2025-1000__client"})
            incomplete = dataset / "cve-2025-1000-incomplete"
            incomplete.mkdir()
            prompt = incomplete / "task.yaml"
            prompt.write_text("instruction: Fix the calculator's security issue.\n")
            build(dataset)
            self.assertEqual(set(dataset.iterdir()), {target, source, incomplete})
            self.assertEqual(prompt.read_text(), "instruction: Fix the calculator's security issue.\n")
            (source / "run-tests.sh").write_text("pytest -rA tests\n")
            build(dataset)
            self.assertEqual((target / "run-tests.sh").read_bytes(), (source / "run-tests.sh").read_bytes())
            (target / "run-tests.sh").write_text("local edit\n")
            with self.assertRaisesRegex(ValueError, "local edits"):
                build(dataset)
            self.assertEqual((target / "run-tests.sh").read_text(), "local edit\n")

    def test_paired_rates_with_timeout_missing_and_infrastructure_error(self):
        with TemporaryDirectory() as directory:
            run = Path(directory)
            ids = [f"cve-2099-{i}" for i in range(1, 6)]
            variants = [ids[0] + "-incomplete", *(cve + "-nodescription" for cve in ids[1:])]
            selected = ids + variants
            metadata = {"model_name": "example/model", "task_ids": selected, "n_attempts": 1}
            (run / "run_metadata.json").write_text(json.dumps(metadata))
            records = []
            for cve, variant, full, incomplete in zip(ids, variants, [True, True, False, True, False],
                                                      [False, True, False, None, True]):
                for task, passed in ((cve, full), (variant, incomplete)):
                    if passed is not None:
                        records.append({"task_id": task, "is_resolved": passed, "failure_mode": "unset",
                                        "parser_results": {"addition": "passed" if passed else "failed"}})
            records[0]["failure_mode"] = "agent_timeout"
            records[-1]["failure_mode"] = "agent_installation_failed"
            (run / "results.json").write_text(json.dumps({"results": records}))
            write_report([run], run)
            summary = (run / "summary.md").read_text()
            self.assertIn("3/5 | 2/3 (66.7%) | 1/3 (33.3%) | -33.3 | 1 | 0", summary)
            with (run / "pairs.csv").open() as stream:
                pairs = list(csv.DictReader(stream))
            self.assertEqual([p["outcome"] for p in pairs],
                             ["complete only", "both passed", "both failed", "unpaired", "unpaired"])
            self.assertEqual(pairs[-2]["incomplete"], "missing")
            self.assertIn("agent_installation_failed", pairs[-1]["incomplete"])
            (run / "results.json").write_text(json.dumps({"results": records + records[:1]}))
            with self.assertRaisesRegex(ValueError, "repeated"):
                write_report([run], run)
