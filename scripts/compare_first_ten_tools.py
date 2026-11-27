"""Time the original and shared test environments with the same reviewed repair tasks."""

import argparse
from contextlib import ExitStack
from pathlib import Path
import json
import re
import subprocess
import sys

import natgen_bench as bench
import time_verified_suite as timing


SHARED_COPY = (
    "COPY --link --from=livecvebench/test-tools:1 "
    "/opt/livecvebench-test-tools /opt/livecvebench-test-tools"
)


def original_image(task):
    lines = [line.strip() for line in (task.path / "Dockerfile").read_text().splitlines()
             if line.strip() and not line.lstrip().startswith("#")]
    expected = f"ghcr.io/fghccv/{task.name}:latest"
    if lines != [f"FROM {expected}", SHARED_COPY]:
        raise ValueError(f"{task.name}: expected the upstream image plus just the shared tools layer")
    return expected


def stage_pair(task, run, reserve):
    log = run / "preparation" / f"{task.name}.log"
    compose, files = bench.prepare_task(task, {}, run, reserve)
    client = compose["services"]["client"]
    baked_tag = client["image"]
    upstream_tag = reserve("natgen-base")
    original_id = bench.pin_image({"image": original_image(task)}, upstream_tag, log,
                                  platform=client.get("platform"), pull_policy="missing")
    layers = bench.natgen.command(
        ["docker", "image", "inspect", "--format", "{{json .RootFS.Layers}}", original_id, task.baseline_id],
        log, 30,
    ).decode().splitlines()
    original, baked = map(json.loads, layers)
    if len(baked) != len(original) + 1 or baked[:-1] != original:
        raise ValueError(f"{task.name}: optimized image is not the original image plus one layer")
    for variant, tag, check in (("baseline", upstream_tag, "! -x"), ("baked", baked_tag, "-x")):
        bench.natgen.command(["docker", "run", "--rm", "--network", "none", "--entrypoint", "/bin/sh",
                              tag, "-c", f"test {check} /opt/livecvebench-test-tools/bin/pytest"], log, 60)
        client["image"] = tag
        bench.stage_task(task, run / "datasets" / variant, compose, files)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", choices=bench.MODELS, default="deepseek-v4.1-flash")
    parser.add_argument("--run-dir", type=Path, required=True, help="New directory for both runs and timings")
    parser.add_argument("--tb", type=Path)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    tasks = bench.select_tasks(bench.VERIFIED_SUITE, first_ten_verified=True)
    for task in tasks:
        if task.review_error or task.review is None:
            parser.error(f"{task.name}: {task.review_error or 'missing functional review'}")
        original_image(task)
        if '/opt/livecvebench-test-tools/bin/pytest' not in task.reviewed_inputs[Path("run-tests.sh")]:
            parser.error(f"{task.name}: shared pytest missing from staged runner")
    print(f"{bench.MODELS[args.model]}: {len(tasks)} paired tasks, {2 * len(tasks)} trials", flush=True)
    if args.dry_run:
        print("\n".join(task.name for task in tasks))
        return 0

    tb, key = bench.benchmark_environment(parser, args.tb)
    run = args.run_dir.resolve()
    if run.exists():
        parser.error(f"Choose a new run directory to preserve existing results: {run}")
    if not re.fullmatch(r"[A-Za-z0-9._-]+", run.name):
        parser.error("Use letters, digits, dots, underscores or hyphens in the run directory name")
    run.mkdir(mode=0o700, parents=True)
    (run / "preparation").mkdir()
    (run / "terminal-bench").mkdir()
    log = run / "docker.log"
    bench.natgen.command(["docker", "build", "-t", "livecvebench/test-tools:1",
                          str(bench.ROOT / "tools/test-tools")], log, 1800)
    runs = {}
    failed = False
    with ExitStack() as images:
        for task in tasks:
            state = run / "images" / task.name
            state.mkdir(parents=True)
            reserve = images.enter_context(bench.task_image_scope(state, log))
            stage_pair(task, run, reserve)
        for variant in ("baseline", "baked"):
            result = bench.benchmark(tb, variant, args.model, run / "datasets" / variant, run, key)
            failed |= bool(result.error)
            runs[variant] = timing.load_run(result.path.parent) if result.path else ({}, {})
    status = timing.report({t.name: "shared" for t in tasks}, runs, run)
    return int(failed or status)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, bench.natgen.ConfigurationNeeded, bench.natgen.CommandFailed,
            subprocess.CalledProcessError) as error:
        sys.exit(str(error))
