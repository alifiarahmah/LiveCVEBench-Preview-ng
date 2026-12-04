"""Command line entry point for applying NatGen to task images."""

import argparse
import json
from pathlib import Path
import sys
import tarfile
import tempfile

import yaml

from ..tasks import (
    CATALOG_AFFECTED_FILES_REQUIRED, VERIFIED_SUITE, is_verified_dataset, merge_task_profile, task_catalog,
)
from ..utils.fs import load_mapping, write_json_atomic
from ..utils.process import CommandFailed, ConfigurationNeeded
from ..transform import TRANSFORM_NAMES
from .process import process_task
from .profiles import AFFECTED_FILES_REQUIRED, COMPOSE_FILES, CVE_TASK_ID, describe_task, profile_for


ROOT = Path(__file__).resolve().parents[4]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, default=VERIFIED_SUITE)
    parser.add_argument("--task", help="Task directory name; omit to process all tasks")
    parser.add_argument("--profiles", type=Path,
                        help="YAML with task overrides. Verified affected_files come from the bundled catalog")
    parser.add_argument(
        "--repository-source", action="store_true",
        help="Scan source_roots for non-CVE tasks outside verified datasets and report per-file coverage",
    )
    parser.add_argument("--output", type=Path, default=ROOT / "runs/natgen")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--discover-only", action="store_true", help="Inspect the task configs without Docker")
    modes.add_argument("--transform-only", action="store_true", help="Extract and transform without building a derived image")
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument(
        "--transform", action="append", choices=TRANSFORM_NAMES,
        help="Repeat to select transforms; defaults to all in repository mode and operand_swap otherwise",
    )
    parser.add_argument("--build-timeout", type=int, default=1800, metavar="SECONDS")
    parser.add_argument("--smoke-timeout", type=int, default=60, metavar="SECONDS")
    args = parser.parse_args(argv)
    defaults = TRANSFORM_NAMES if args.repository_source else ("operand_swap",)
    args.transform = list(dict.fromkeys(args.transform or defaults))
    if not 0 <= args.seed <= 2**32 - 1 or min(args.build_timeout, args.smoke_timeout) < 1:
        parser.error("Seed must be an unsigned 32-bit integer and timeouts must be positive")
    dataset = args.dataset.resolve()
    if not dataset.is_dir():
        parser.error(f"Dataset directory does not exist: {dataset}")
    verified = is_verified_dataset(dataset)
    if args.repository_source and verified:
        parser.error(f"{CATALOG_AFFECTED_FILES_REQUIRED}. Remove --repository-source.")
    tasks = sorted(
        p for p in dataset.iterdir() if p.is_dir() and not p.is_symlink()
        and ((p / "Dockerfile").is_file() or any((p / f).is_file() for f in COMPOSE_FILES))
    )
    if args.task:
        tasks = [task for task in tasks if task.name == args.task]
    if not tasks:
        parser.error("No matching Docker tasks")
    if args.repository_source and any(CVE_TASK_ID.fullmatch(task.name) for task in tasks):
        parser.error("CVE tasks require reviewed affected_files. Remove --repository-source.")
    try:
        catalog = task_catalog(dataset)
        profiles = load_mapping(args.profiles) if args.profiles else {}
    except (ConfigurationNeeded, OSError, ValueError, yaml.YAMLError) as error:
        parser.error(str(error))
    run = None
    if not args.discover_only:
        args.output.mkdir(parents=True, exist_ok=True)
        run = Path(tempfile.mkdtemp(prefix="run-", dir=args.output.resolve()))
        print(f"Run reports: {run}", file=sys.stderr)
    reports = []
    good = {"discovered", "unchanged", "transformed", "built-unverified", "validated"}
    for task in tasks:
        directory = run / task.name if run is not None else None
        result = {"task": task.name, "seed": args.seed, "transformations": args.transform}
        requires_affected_files = verified or CVE_TASK_ID.fullmatch(task.name) is not None
        if requires_affected_files:
            result.update(scope="affected-files", affected_files=[])
        else:
            result["scope"] = "repository"
        if directory is not None:
            directory.mkdir()
        try:
            overrides = profiles.get(task.name, {})
            if not isinstance(overrides, dict):
                raise ConfigurationNeeded(f"Invalid profile for {task.name}")
            profile = merge_task_profile(catalog.get(task.name, {}), overrides, catalog_files_only=verified)
            profile = profile_for({task.name: profile}, task.name, args.repository_source)
            if args.repository_source:
                profile.pop("affected_files", None)
            elif "affected_files" in profile:
                result.update(scope="affected-files", affected_files=profile["affected_files"])
            elif requires_affected_files:
                raise ConfigurationNeeded(CATALOG_AFFECTED_FILES_REQUIRED if verified else AFFECTED_FILES_REQUIRED)
            plan = describe_task(task, profile)
            # Build argument values may contain credentials. Keep only names in reports.
            result["plan"] = {**plan, **({"args": sorted(plan["args"])} if "args" in plan else {})}
            result["configured_source_roots"] = profile.get("source_roots")
            if args.repository_source:
                result["configured_include_dirs"] = profile.get("include_dirs", [])
            if directory is None:
                result["status"] = "discovered"
            else:
                result.update(process_task(plan, profile, directory, args))
        except (ConfigurationNeeded, yaml.YAMLError) as error:
            result.update(status="configuration-needed", reason=str(error))
        except (CommandFailed, OSError, ValueError, ImportError, tarfile.TarError) as error:
            result.update(status="failed", reason=str(error))
        reports.append(result)
        if directory is not None:
            write_json_atomic(directory / "manifest.json", result)
            write_json_atomic(run / "summary.json", reports)
            print(f"{task.name}: {result['status']}", file=sys.stderr)
    print(json.dumps(reports, indent=2))
    return 0 if all(report["status"] in good for report in reports) else 1


if __name__ == "__main__":
    sys.exit(main())
