#!/usr/bin/env python3
"""Compare the original and baked test environments for the verified pilot."""

import argparse
from dataclasses import asdict, dataclass
from datetime import datetime
import json
import os
from pathlib import Path
import shutil
import statistics
import subprocess
import tempfile
import time
from uuid import uuid4

import yaml


ROOT = Path(__file__).resolve().parents[1]
DATASET = Path("tasks/LiveCVEBench-verified")
TASKS = ("cve-2025-6715", "cve-2025-9157", "cve-2025-14967")
REGISTRY = "ghcr.io/alifiarahmah"
RELEASE = "verified-pilot-v1"
PLATFORM = "linux/amd64"


@dataclass
class MeasuredRun:
    variant: str
    repetition: int
    wall_seconds: float
    test_seconds: dict[str, float]
    test_outcomes: dict[str, dict[str, str]]
    problems: list[str]


def base_image(dockerfile: Path) -> str:
    for line in dockerfile.read_text().splitlines():
        if line.startswith("FROM "):
            return line.split()[1]
    raise ValueError(f"Missing base image in {dockerfile}")


def published_image(reference: str) -> str:
    if not reference.startswith(f"{REGISTRY}/") or "@sha256:" not in reference:
        raise ValueError(
            f"Expected a published pilot digest, got {reference}. "
            "Use --local-images to compare the locally built pilot."
        )
    return reference


def stage_datasets(destination: Path, local_images: bool) -> set[str]:
    images = set()
    for task in TASKS:
        source = ROOT / DATASET / task
        upstream = base_image(source / "Dockerfile.build")
        if "@sha256:" not in upstream:
            raise ValueError(f"Unpinned baseline image for {task}: {upstream}")
        compose = yaml.safe_load((source / "docker-compose.yaml").read_text())
        services = compose["services"]
        if local_images:
            baked = f"{REGISTRY}/{task}:{RELEASE}"
            if task == "cve-2025-14967":
                services["db"]["image"] = f"{REGISTRY}/{task}-db:{RELEASE}"
        else:
            baked = published_image(base_image(source / "Dockerfile"))
            if services["client"]["image"] != baked:
                raise ValueError(f"Compose and Dockerfile image references differ for {task}")
            if task == "cve-2025-14967":
                published_image(services["db"]["image"])
        for service in services.values():
            service.pop("build", None)
            service["platform"] = PLATFORM
            service["pull_policy"] = "never"

        for variant, image in (("baseline", upstream), ("baked", baked)):
            staged = destination / variant / task
            # The same runner waits for service readiness in both images and
            # falls back to installing dependencies in the upstream image.
            shutil.copytree(source, staged, symlinks=True)
            services["client"]["image"] = image
            images.update(service["image"] for service in services.values())
            (staged / "docker-compose.yaml").write_text(yaml.safe_dump(compose, sort_keys=False))
    return images


def preload(images: set[str], local_images: bool) -> None:
    for reference in sorted(images):
        inspect = ["docker", "image", "inspect", "--format", "{{.Os}}/{{.Architecture}}", reference]
        info = subprocess.run(inspect, capture_output=True, text=True, check=False)
        if info.returncode != 0:
            if local_images and reference.startswith(f"{REGISTRY}/"):
                raise ValueError(f"Missing locally built image: {reference}")
            subprocess.run(["docker", "pull", "--platform", PLATFORM, reference], check=True)
            info = subprocess.run(inspect, capture_output=True, text=True, check=True)
        if info.stdout.strip() != PLATFORM:
            raise ValueError(f"Expected {PLATFORM} for {reference}, got {info.stdout.strip()}")


def read_results(path: Path, measurement: MeasuredRun) -> None:
    try:
        results = json.loads(path.read_text())["results"]
    except (OSError, ValueError, KeyError) as error:
        measurement.problems.append(f"Cannot read {path}: {error}")
        return
    tasks_seen = [result["task_id"] for result in results]
    if sorted(tasks_seen) != sorted(TASKS):
        measurement.problems.append(f"Expected one result per pilot task, received {tasks_seen}")
    for result in results:
        task = result["task_id"]
        outcomes = result.get("parser_results") or {}
        measurement.test_outcomes[task] = outcomes
        failure = result.get("failure_mode")
        if (failure not in ("unset", "none") or not result.get("is_resolved")
                or set(outcomes.values()) != {"passed"}):
            measurement.problems.append(f"{task} failed: {failure}, {outcomes}")
        try:
            started = datetime.fromisoformat(result["test_started_at"])
            ended = datetime.fromisoformat(result["test_ended_at"])
            seconds = (ended - started).total_seconds()
            if seconds <= 0:
                raise ValueError("nonpositive test duration")
            measurement.test_seconds[task] = seconds
        except (KeyError, TypeError, ValueError) as error:
            measurement.problems.append(f"{task} has invalid test timing: {error}")


def measure(tb: str, dataset: Path, output: Path, run_id: str, variant: str, repeat: int) -> MeasuredRun:
    command = [
        tb, "run", "--dataset-path", str(dataset / variant), "--agent", "oracle",
        "--n-concurrent", "1", "--no-rebuild", "--no-cleanup",
        "--output-path", str(output), "--run-id", run_id,
    ]
    for task in TASKS:
        command.extend(("--task-id", task))
    print(f"Running {variant}, repetition {repeat}", flush=True)
    env = {**os.environ, "LITELLM_LOCAL_MODEL_COST_MAP": "True"}
    with (output / f"{run_id}.log").open("w") as log:
        start = time.monotonic()
        run = subprocess.run(command, stdout=log, stderr=subprocess.STDOUT, env=env, check=False)
        elapsed = time.monotonic() - start
    result = MeasuredRun(variant, repeat, elapsed, {}, {}, [])
    if run.returncode:
        result.problems.append(f"Terminal Bench exited {run.returncode}. See {run_id}.log")
    read_results(output / run_id / "results.json", result)
    return result


def change(baseline: list[float], baked: list[float]) -> dict[str, float]:
    before, after = statistics.median(baseline), statistics.median(baked)
    return {
        "baseline_seconds": before,
        "baked_seconds": after,
        "seconds_saved": before - after,
        "percent_saved": 100 * (before - after) / before,
    }


def report(runs: list[MeasuredRun], output: Path, images: set[str]) -> int:
    problems = [
        f"{run.variant} repetition {run.repetition}: {problem}"
        for run in runs for problem in run.problems
    ]
    for run in runs[1:]:
        if run.test_outcomes != runs[0].test_outcomes:
            problems.append(f"Different test outcomes in {run.variant} repetition {run.repetition}")
    summary = {
        "cache": "warm",
        "images": sorted(images),
        "runs": [asdict(run) for run in runs],
        "problems": problems,
    }
    if not problems:
        baseline = [run for run in runs if run.variant == "baseline"]
        baked = [run for run in runs if run.variant == "baked"]
        summary["suite_wall_time"] = change(
            [run.wall_seconds for run in baseline], [run.wall_seconds for run in baked],
        )
        summary["test_time_by_task"] = {
            task: change(
                [run.test_seconds[task] for run in baseline],
                [run.test_seconds[task] for run in baked],
            )
            for task in TASKS
        }
    (output / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    for problem in problems:
        print(problem)
    print(f"Results written to {output / 'summary.json'}")
    return int(bool(problems))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, required=True, help="New directory for logs and results")
    parser.add_argument("--repeats", type=int, default=3, help="Number of paired repetitions")
    parser.add_argument("--tb", default="tb", help="Terminal Bench executable")
    parser.add_argument("--local-images", action="store_true", help="Use locally built pilot tags")
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("--repeats must be positive")
    tb = shutil.which(args.tb)
    if tb is None:
        parser.error(f"Terminal Bench executable not found: {args.tb}")
    output = args.output_dir.resolve()
    run_prefix = f"pilot-{uuid4().hex[:8]}"

    try:
        with tempfile.TemporaryDirectory(prefix="verified-pilot-") as temp:
            dataset = Path(temp)
            images = stage_datasets(dataset, args.local_images)
            preload(images, args.local_images)
            output.mkdir(parents=True)
            runs = []
            for repeat in range(1, args.repeats + 1):
                variants = ("baseline", "baked") if repeat % 2 else ("baked", "baseline")
                for variant in variants:
                    run_id = f"{run_prefix}-{repeat:02d}-{variant}"
                    runs.append(measure(tb, dataset, output, run_id, variant, repeat))
                first, second = runs[-2:]
                if first.problems or second.problems or first.test_outcomes != second.test_outcomes:
                    break
            return report(runs, output, images)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"Pilot comparison could not run: {error}\n")


if __name__ == "__main__":
    raise SystemExit(main())
