"""Command line entry point for the NatGen benchmark."""

import argparse
from datetime import datetime, timezone
from pathlib import Path
import re
import sys

from .utils.fs import load_mapping
from .utils.process import ConfigurationNeeded
from .config import (
    DEFAULT_AGENT_TIMEOUT_SEC, DEFAULT_TEST_TIMEOUT_SEC, FIXTURE, GRADING_NOTE,
    MODELS, OPENCODE_VERSION, ROOT, TASK_ERRORS, model_id, model_key,
)
from .report.results import selection_summary
from .runner import benchmark_environment, execute
from .docker.cache import CACHE_ROOT
from .docker.preflight import missing_modules
from .docker.profiles import AFFECTED_FILES_REQUIRED, CVE_TASK_ID, profile_for
from .tasks import (
    CATALOG_AFFECTED_FILES_REQUIRED, NEEDS_REVIEW, VERIFIED_SUITE, is_verified_dataset, merge_task_profile,
    select_tasks,
)


def run_id():
    return datetime.now(timezone.utc).strftime("%Y%m%dt%H%M%S.%fz")


def bench(argv=None):
    parser = argparse.ArgumentParser(
        prog="natgen_bench.py", description=__doc__,
        epilog="Other commands: time, docker, flatten, transform. Run 'natgen_bench.py help' for details.",
    )
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--fixture", action="store_true", help="Run the included harmless inventory task")
    source.add_argument("--first-ten-verified", action="store_true",
                        help="Run the first ten LiveCVEBench-verified tasks")
    source.add_argument("--dataset", "--dataset-path", dest="dataset", type=Path,
                        help="Terminal-Bench task directory or dataset containing task directories")
    parser.add_argument("--checks", type=Path,
                        help="YAML catalog of task profiles. Verified affected_files come from the bundled catalog")
    parser.add_argument("--profiles", type=Path,
                        help="YAML with task overrides. Verified affected_files come from the bundled catalog")
    parser.add_argument("--repository-source", action="store_true",
                        help="Transform the full source tree for non-CVE tasks outside verified datasets")
    parser.add_argument("--model", action="append", default=[], metavar="MODEL",
                        help="OpenRouter owner/model, openrouter/owner/model, or built-in alias. "
                             f"Repeat to select multiple (default: {', '.join(MODELS)})")
    parser.add_argument("--no-variant-cache", action="store_true", help="Bypass validated-image cache reads and writes")
    parser.add_argument("--skip-baseline", action="store_true",
                        help="Build NatGen images and run only the NatGen benchmark")
    parser.add_argument("--reuse-baseline", type=Path,
                        help="Load baseline results from a previous run directory instead of re-running")
    parser.add_argument("--task", action="append", default=[], help="Select an exact task ID; repeat to select multiple")
    parser.add_argument("--task-id", action="append", default=[], help="Include a task ID glob; repeat to include more")
    parser.add_argument("--exclude-task-id", action="append", default=[], help="Exclude a task ID glob; repeat to exclude more")
    parser.add_argument("--dry-run", action="store_true", help="Show the tasks and maximum trials without running them")
    parser.add_argument("--output", type=Path, default=ROOT / "runs/natgen-bench",
                        help="Parent directory for automatic run directories (default: runs/natgen-bench)")
    parser.add_argument("--run-dir", type=Path,
                        help="Create or resume a run in this directory (default: a UTC timestamp under --output)")
    parser.add_argument("--tb", type=Path, help="Terminal-Bench executable (defaults to the active venv, then .venv-tb)")
    parser.add_argument("--global-agent-timeout-sec", type=int, default=DEFAULT_AGENT_TIMEOUT_SEC,
                        help="Timeout in seconds for each agent trial (default: %(default)s)")
    parser.add_argument("--global-test-timeout-sec", type=int, default=DEFAULT_TEST_TIMEOUT_SEC,
                        help="Timeout in seconds for each test run (default: %(default)s)")
    parser.add_argument("--docker-prefix",
                        help="Prefix for Docker image repositories and Terminal-Bench run IDs so images and containers identify this run (default: none)")
    args = parser.parse_args(argv)
    try:
        models = list(dict.fromkeys(model_key(model) for model in args.model)) or list(MODELS)
    except ValueError as error:
        parser.error(str(error))
    if args.global_agent_timeout_sec <= 0 or args.global_test_timeout_sec <= 0:
        parser.error("Agent and test timeouts must be positive")
    docker_prefix = args.docker_prefix or ""
    if docker_prefix and not re.fullmatch(r"[a-z0-9](?:[a-z0-9._-]*[a-z0-9])?", docker_prefix):
        parser.error("--docker-prefix must be lowercase letters, digits, dots, dashes or underscores, "
                     "starting and ending with a letter or digit (for example: xyz)")

    if args.fixture and (args.profiles or args.checks):
        parser.error("--fixture uses its bundled profiles and checks")
    if args.fixture:
        dataset = FIXTURE / "tasks"
    elif args.first_ten_verified:
        dataset = VERIFIED_SUITE.resolve()
    else:
        dataset = args.dataset.resolve()
    verified = is_verified_dataset(dataset)
    repository_source = args.repository_source or args.fixture
    if repository_source and verified:
        parser.error(f"{CATALOG_AFFECTED_FILES_REQUIRED}. Remove --repository-source.")
    profile_file = FIXTURE / "profiles.yaml" if args.fixture else args.profiles
    try:
        profiles = load_mapping(profile_file) if profile_file else {}
        tasks = select_tasks(
            dataset, args.task, args.task_id, args.exclude_task_id,
            checks=args.checks, first_ten_verified=args.first_ten_verified,
        )
    except TASK_ERRORS as error:
        parser.error(str(error))
    if repository_source and any(CVE_TASK_ID.fullmatch(task.name) for task in tasks):
        parser.error("CVE tasks require reviewed affected_files. Remove --repository-source.")
    missing_targets = []
    for task in tasks:
        if task.review_error:
            continue
        overrides = profiles.get(task.name, {})
        if not isinstance(overrides, dict):
            parser.error(f"Invalid profile for {task.name}")
        profile = merge_task_profile(task.catalog or {}, overrides, catalog_files_only=verified)
        if verified and "affected_files" not in profile:
            task.review_error = CATALOG_AFFECTED_FILES_REQUIRED
            continue
        if repository_source:
            profile.pop("affected_files", None)
        elif "affected_files" not in profile:
            if CVE_TASK_ID.fullmatch(task.name):
                task.review_error = AFFECTED_FILES_REQUIRED
            else:
                missing_targets.append(task.name)
        try:
            profiles[task.name] = profile_for({task.name: profile}, task.name, repository_source=True,
                                              discover_roots=True)
        except ConfigurationNeeded as error:
            parser.error(f"{task.name}: {error}")
    if missing_targets:
        parser.error(f"Set affected_files in task profiles or use --repository-source: {', '.join(missing_targets)}")
    runnable = [task for task in tasks if not task.review_error]
    if args.dry_run:
        print(f"Dataset: {dataset}")
        print(selection_summary(tasks))
        print(f"NatGen scope: {'repository' if repository_source else 'affected files'}")
        natgen_runnable = 0
        for task in tasks:
            if task.review_error:
                print(f"  {task.name}: {NEEDS_REVIEW} ({task.review_error})")
                continue
            status = "runnable"
            affected_files = profiles.get(task.name, {}).get("affected_files")
            missing = missing_modules(task.path) if affected_files else []
            if missing:
                status += " (NatGen preflight needs " + ", ".join(f"tests/{name}" for name in missing) + ")"
            else:
                natgen_runnable += 1
            print(f"  {task.name}: {status}")
        print(f"Agent: OpenCode {OPENCODE_VERSION}")
        print(f"Models: {', '.join(model_id(model) for model in models)}")
        print(GRADING_NOTE)
        if any(profiles.get(task.name, {}).get("affected_files") for task in runnable):
            print("NatGen preflight requires every functional case to pass and every security case to fail an assertion.")
        run_baseline = not (args.skip_baseline or args.reuse_baseline)
        baseline_runnable = len(runnable) if run_baseline else 0
        stages_label = "baseline and NatGen" if run_baseline else "NatGen"
        print(f"Maximum trials: {(baseline_runnable + natgen_runnable) * len(models)} ({stages_label})")
        return 0

    tb, api_key = benchmark_environment(parser, args.tb) if runnable else (None, "")
    if args.run_dir is not None:
        run = args.run_dir.resolve()
        run.mkdir(mode=0o700, parents=True, exist_ok=True)
    else:
        run = args.output.resolve() / run_id()
        run.mkdir(mode=0o700, parents=True)
    print(f"Run directory: {run}", flush=True)
    if docker_prefix:
        print(f"Docker prefix: {docker_prefix}", flush=True)
    print(selection_summary(tasks), flush=True)
    if runnable:
        print(f"Agent: OpenCode {OPENCODE_VERSION}", flush=True)
    try:
        return execute(
            tb, tasks, profiles, run, api_key,
            fixture=args.fixture, models=models,
            skip_baseline=args.skip_baseline, reuse_baseline=args.reuse_baseline,
            docker_prefix=docker_prefix, cache_root=None if args.no_variant_cache else CACHE_ROOT,
            agent_timeout_sec=args.global_agent_timeout_sec, test_timeout_sec=args.global_test_timeout_sec,
        )
    except KeyboardInterrupt:
        print("Benchmark interrupted.", file=sys.stderr, flush=True)
        return 130
    except ConfigurationNeeded as error:
        print(f"Aborting: {error}", file=sys.stderr, flush=True)
        return 1


COMMANDS = {
    "bench": "Run OpenCode on baseline and NatGen task images",
    "descriptions": "Build and report paired Terminal-Bench description tasks",
    "time": "Write time.csv for a run, or compare suite timings",
    "docker": "Apply NatGen to task images or build contexts",
    "flatten": "Flatten a local Linux Docker image into one filesystem layer",
    "transform": "Apply NatGen transformations to a source tree",
}


def help_command():
    print("Usage: natgen_bench.py [command] [options]\n")
    print("Commands:")
    for name, summary in COMMANDS.items():
        print(f"  {name:<10} {summary}")
    print("\nWithout a command, the bench options apply:\n")
    print("  natgen_bench.py --fixture --dry-run")
    print("  natgen_bench.py --dataset tasks/LiveCVEBench-verified --dry-run")
    print("\nExamples:")
    print("  natgen_bench.py time runs/natgen-bench/RUN_ID")
    print("  natgen_bench.py time --baseline RUN --baked RUN --output-dir DIR")
    print("  natgen_bench.py docker --discover-only")
    print("  natgen_bench.py transform SRC --diff-only")
    print("\nRun 'natgen_bench.py <command> --help' for a command's options.")
    return 0


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["help"]:
        return help_command()
    if argv and argv[0] in COMMANDS:
        # Import lazily so bench does not load the transform and parser stack.
        if argv[0] == "time":
            from .timing import main as command
        elif argv[0] == "docker":
            from .docker.cli import main as command
        elif argv[0] == "flatten":
            from .docker.flatten import main as command
        elif argv[0] == "transform":
            from .transform.cli import main as command
        elif argv[0] == "descriptions":
            from .descriptions import main as command
        else:
            command = bench
        return command(argv[1:])
    return bench(argv)


if __name__ == "__main__":
    sys.exit(main())
