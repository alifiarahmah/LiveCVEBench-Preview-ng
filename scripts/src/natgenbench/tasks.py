"""Discover benchmark tasks and prepare their grading inputs."""

from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from hashlib import file_digest, sha256
import json
from pathlib import Path
import re
import shutil

import yaml

from .config import INCOMPLETE_DESCRIPTION_SUFFIX, NO_DESCRIPTION_SUFFIX
from .utils.fs import load_mapping
from .utils.process import ConfigurationNeeded
from .docker.profiles import profile_for


ROOT = Path(__file__).resolve().parents[3]
VERIFIED_SUITE = ROOT / "tasks/LiveCVEBench-verified"
VERIFIED_SUBSET = ROOT / "tasks/LiveCVEBench-verified-100cve"
VERIFIED_EIGHT = ROOT / "tasks/LiveCVEBench-verified-8cve"
VERIFIED_PROFILE_CATALOG = ROOT / "scripts/verified-profile-catalog.yaml"
CATALOG_AFFECTED_FILES_REQUIRED = "Set reviewed affected_files in scripts/verified-profile-catalog.yaml"
TASK_SPEC = Path("task.yaml")
TEST_RUNNER = Path("run-tests.sh")
TESTS = Path("tests")
COMPOSE = Path("docker-compose.yaml")
TASK_ID = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
NEEDS_REVIEW = "needs-review"


@dataclass
class Task:
    path: Path
    baseline_image: str = ""
    baseline_id: str = ""
    prepare_error: str = ""
    transform: dict = field(default_factory=dict)
    review_error: str = ""
    catalog: dict | None = None
    grading_fingerprint: str = ""

    @property
    def name(self):
        return self.path.name


def merge_task_profile(catalog_profile, overrides, *, catalog_files_only):
    if catalog_files_only and "affected_files" in overrides:
        overrides = overrides.copy()
        overrides.pop("affected_files")
    return {**catalog_profile, **overrides}


def load_catalog(path, *, catalog_files_only=False):
    catalog = {}
    for name, entry in load_mapping(path).items():
        if not isinstance(name, str) or not TASK_ID.fullmatch(name) or not isinstance(entry, dict):
            raise ValueError(f"{path}: invalid catalog entry {name!r}")
        profile = entry.get("profile", {})
        if entry.keys() - {"profile"} or not isinstance(profile, dict):
            raise ValueError(f"{path}: invalid catalog entry for {name} (only profile settings are supported)")
        profile = merge_task_profile({}, profile, catalog_files_only=catalog_files_only)
        try:
            profile = profile_for({name: profile}, name, repository_source=True, discover_roots=True,
                                  allow_incomplete=True)
        except ConfigurationNeeded as error:
            raise ValueError(f"{path}: invalid profile for {name}: {error}") from error
        catalog[name] = profile
    return catalog


def discover_tasks(dataset, selected, include, exclude, *, first_ten_verified):
    if not dataset.is_dir():
        raise ValueError(f"Dataset directory does not exist: {dataset}")
    if (dataset / TASK_SPEC).is_file():
        available = {dataset.name: dataset}
    else:
        available = {
            path.name: path for path in sorted(dataset.iterdir())
            if path.is_dir() and not path.is_symlink() and (path / TASK_SPEC).is_file()
        }
    if first_ten_verified:
        if dataset != VERIFIED_SUITE.resolve():
            raise ValueError("First-ten mode requires tasks/LiveCVEBench-verified")
        first_ten = [name for name in available if re.fullmatch(r"cve-\d+-\d+", name)][:10]
        if len(first_ten) < 10:
            raise ValueError("First-ten mode requires at least ten CVE directories")
        available = {name: available[name] for name in first_ten}
    unknown = sorted(set(selected) - available.keys())
    if unknown:
        raise ValueError("Unknown task IDs: " + ", ".join(unknown))
    paths = [
        path for name, path in available.items()
        if (not (selected or include) or name in selected or any(fnmatchcase(name, p) for p in include))
        and not any(fnmatchcase(name, p) for p in exclude)
    ]
    if not paths:
        raise ValueError("No matching task directories containing task.yaml")
    if any(not TASK_ID.fullmatch(path.name) for path in paths):
        raise ValueError("Task IDs must contain at most 64 lowercase letters, digits, dots, underscores or hyphens")
    return paths


def dataset_suite(dataset):
    return dataset.parent if (dataset / TASK_SPEC).is_file() else dataset


def is_verified_dataset(dataset):
    return dataset_suite(dataset) in (VERIFIED_SUITE.resolve(), VERIFIED_SUBSET.resolve(), VERIFIED_EIGHT.resolve())


def task_catalog(dataset, checks=None):
    verified = is_verified_dataset(dataset)
    catalog = load_catalog(VERIFIED_PROFILE_CATALOG) if verified else {}
    overrides = load_catalog(checks, catalog_files_only=verified) if checks is not None else {}
    if dataset_suite(dataset) in (VERIFIED_SUBSET.resolve(), VERIFIED_EIGHT.resolve()):
        for profiles in (catalog, overrides):
            for name, profile in list(profiles.items()):
                if re.fullmatch(r"cve-\d{4}-\d+", name):
                    profiles.setdefault(name + NO_DESCRIPTION_SUFFIX, profile)
                    profiles.setdefault(name + INCOMPLETE_DESCRIPTION_SUFFIX, profile)
    for name, profile in overrides.items():
        catalog[name] = {**catalog.get(name, {}), **profile}
    return catalog


def select_tasks(dataset, selected=(), include=(), exclude=(), *, checks=None, first_ten_verified=False):
    dataset = dataset.resolve()
    paths = discover_tasks(dataset, selected, include, exclude, first_ten_verified=first_ten_verified)
    catalog = task_catalog(dataset, checks)
    tasks = []
    for path in paths:
        task = Task(path, catalog=catalog.get(path.name))
        try:
            task.grading_fingerprint = grading_fingerprint(task)
        except (ConfigurationNeeded, OSError, ValueError, yaml.YAMLError) as error:
            task.review_error = str(error)
        tasks.append(task)
    return tasks


def grading_files(task):
    tests = task.path / TESTS
    runner = task.path / TEST_RUNNER
    spec = task.path / TASK_SPEC
    if not tests.is_dir() or not runner.is_file():
        raise ValueError("Task grading requires tests/ and run-tests.sh")
    entries = [spec, runner, tests, *tests.rglob("*")]
    if any(path.is_symlink() or not (path.is_dir() or path.is_file()) for path in entries):
        raise ValueError("Task grading inputs must be regular files inside the task")
    return [path for path in entries if path.is_file()]


def grading_fingerprint(task):
    entries = {}
    for path in grading_files(task):
        with path.open("rb") as stream:
            entries[str(path.relative_to(task.path))] = file_digest(stream, "sha256").hexdigest()
    return sha256(json.dumps(entries, sort_keys=True).encode("utf-8")).hexdigest()


def verify_task_inputs(task):
    if grading_fingerprint(task) != task.grading_fingerprint:
        raise ValueError("Grading inputs changed after selection")


def stage_task(task, dataset, compose, files):
    verify_task_inputs(task)
    target = dataset / task.name
    target.mkdir(parents=True)
    files = files | {TASK_SPEC, TEST_RUNNER, TESTS}
    for relative in sorted(files):
        source, destination = task.path / relative, target / relative
        if source.is_dir():
            shutil.copytree(source, destination, dirs_exist_ok=True)
        else:
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, destination)
    (target / COMPOSE).write_text(yaml.safe_dump(compose, sort_keys=False), encoding="utf-8")


def stage_transformed(task, baseline_dataset, transformed_dataset):
    target = transformed_dataset / task.name
    shutil.copytree(baseline_dataset / task.name, target)
    path = target / COMPOSE
    compose = load_mapping(path)
    image_key = "image_id" if task.transform.get("scope") == "affected-files" else "image"
    compose["services"]["client"]["image"] = task.transform[image_key]
    path.write_text(yaml.safe_dump(compose, sort_keys=False), encoding="utf-8")
