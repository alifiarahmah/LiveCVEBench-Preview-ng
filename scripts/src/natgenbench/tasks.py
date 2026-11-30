"""Discover benchmark tasks and prepare their grading inputs."""

import ast
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from hashlib import file_digest, sha256
import json
from pathlib import Path
import re
import shlex
import shutil

import yaml

from .utils.fs import load_mapping
from .utils.process import ConfigurationNeeded
from .docker.profiles import COMPOSE_FILES, profile_for


ROOT = Path(__file__).resolve().parents[3]
VERIFIED_SUITE = ROOT / "tasks/LiveCVEBench-verified"
VERIFIED_CHECKS = ROOT / "examples/natgen-bench/verified-checks.yaml"
TASK_SPEC = Path("task.yaml")
TEST_RUNNER = Path("run-tests.sh")
TESTS = Path("tests")
FUNCTIONAL_TEST = TESTS / "test_func.py"
CONFTEST = TESTS / "conftest.py"
COMPOSE = Path("docker-compose.yaml")
REVIEWED_FILES = (TASK_SPEC, TEST_RUNNER, FUNCTIONAL_TEST, COMPOSE)
TASK_ID = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
TEST_SELECTOR = re.compile(r"(?:Test\w*::)?test_\w+")
ACTIVE_CHECKS = {"test_vuln.py", "poc.py", "poc.sh", "exploit.py", "exploit.sh"}
NEEDS_REVIEW = "needs-review"


@dataclass(frozen=True)
class Review:
    input_digest: str
    tests: tuple[str, ...]
    instruction: str | None
    profile: dict
    shared_tools_digest: str | None = None
    conftest_digest: str | None = None


@dataclass
class Task:
    path: Path
    baseline_image: str = ""
    baseline_id: str = ""
    prepare_error: str = ""
    transform: dict = field(default_factory=dict)
    review_error: str = ""
    review: Review | None = None
    reviewed_inputs: dict[Path, str] = field(default_factory=dict, repr=False)
    grading_fingerprint: str = ""

    @property
    def name(self):
        return self.path.name


def load_reviews(path):
    reviews = {}
    for name, entry in load_mapping(path).items():
        if not isinstance(name, str) or not TASK_ID.fullmatch(name) or not isinstance(entry, dict):
            raise ValueError(f"{path}: invalid reviewed task entry {name!r}")
        digest = entry.get("input_digest")
        shared_digest = entry.get("shared_tools_digest")
        conftest_digest = entry.get("conftest_digest")
        tests = entry.get("tests")
        instruction = entry.get("instruction")
        profile = entry.get("profile", {})
        if (entry.keys() - {"input_digest", "shared_tools_digest", "conftest_digest", "tests", "instruction", "profile"}
                or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
                or ("shared_tools_digest" in entry and (
                    not isinstance(shared_digest, str) or not re.fullmatch(r"[0-9a-f]{64}", shared_digest)
                    or shared_digest == digest))
                or ("conftest_digest" in entry and (
                    not isinstance(conftest_digest, str) or not re.fullmatch(r"[0-9a-f]{64}", conftest_digest)))
                or not isinstance(tests, list) or not tests
                or any(not isinstance(test, str) or not TEST_SELECTOR.fullmatch(test) for test in tests)
                or len(set(tests)) != len(tests)
                or (instruction is not None and (not isinstance(instruction, str) or not instruction.strip()))):
            raise ValueError(f"{path}: invalid reviewed inputs for {name}")
        try:
            profile = profile_for({name: profile}, name, repository_source=True, discover_roots=True)
        except ConfigurationNeeded as error:
            raise ValueError(f"{path}: invalid profile for {name}: {error}") from error
        reviews[name] = Review(digest, tuple(tests), instruction, profile, shared_digest, conftest_digest)
    return reviews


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


def select_tasks(dataset, selected=(), include=(), exclude=(), *, checks=None, first_ten_verified=False):
    dataset = dataset.resolve()
    paths = discover_tasks(dataset, selected, include, exclude, first_ten_verified=first_ten_verified)
    suite = VERIFIED_SUITE.resolve()
    reviews = {}
    if (dataset == suite or dataset.parent == suite) and (checks is None or VERIFIED_CHECKS.exists()):
        reviews = load_reviews(VERIFIED_CHECKS)
    if checks is not None:
        reviews.update(load_reviews(checks))
    bundled = [
        path.resolve() for path in (ROOT / "tasks").glob("*")
        if path.is_dir() and path.name.startswith(("LiveCVEBench", "PatchEval"))
    ]
    tasks = []
    for path in paths:
        task = Task(path, review=reviews.get(path.name))
        try:
            if task.review is not None:
                task.reviewed_inputs = reviewed_task_inputs(task)
            elif any(path.is_relative_to(suite_path) for suite_path in bundled):
                raise ValueError("No reviewed functional checks for this task")
            task.grading_fingerprint = grading_fingerprint(task)
        except (ConfigurationNeeded, OSError, ValueError, SyntaxError, yaml.YAMLError) as error:
            task.review_error = str(error)
        tasks.append(task)
    return tasks


def reviewed_test_module(source, selected):
    module = ast.parse(source)
    found = set()

    def keep_test(node, prefix=""):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) or not node.name.startswith("test_"):
            return True
        selector = prefix + node.name
        if selector not in selected:
            return False
        found.add(selector)
        return True

    module.body = [node for node in module.body if not isinstance(node, ast.If) and keep_test(node)]
    for node in module.body:
        if isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
            node.body = [member for member in node.body if keep_test(member, f"{node.name}::")] or [ast.Pass()]
    if found != set(selected):
        raise ValueError("One or more reviewed functional tests are missing")
    return ast.unparse(module) + "\n"


def reviewed_task_inputs(task):
    files = [task.path / relative for relative in REVIEWED_FILES]
    if (task.path / TESTS).is_symlink() or any(path.is_symlink() or not path.is_file() for path in files):
        raise ValueError("Review requires regular task, test, runner, and Compose files")
    if any((task.path / name).exists() for name in COMPOSE_FILES if name != COMPOSE.name):
        raise ValueError("Review requires a single Compose file")
    contents = [path.read_text(encoding="utf-8") for path in files]
    digest = sha256("\0".join(contents).encode("utf-8")).hexdigest()
    if digest not in (task.review.input_digest, task.review.shared_tools_digest):
        raise ValueError("Reviewed inputs changed")

    config = yaml.safe_load(contents[0])
    if not isinstance(config, dict):
        raise ValueError("Review requires a task specification mapping")
    instruction = task.review.instruction or config.get("instruction")
    if not isinstance(instruction, str) or not instruction.strip():
        raise ValueError("Review requires a repair instruction")
    config["instruction"] = instruction.rstrip() + (
        "\n\nLimit your work to a local source repair and verify it using ordinary application behavior.\n"
    )
    runner = '"${pytest_command[@]}"' if digest == task.review.shared_tools_digest else "uv run pytest"
    setup, pytest_command, _ = contents[1].partition(f"\n{runner} ")
    if not pytest_command:
        raise ValueError(f"Review requires a `{runner}` command at the start of a line")
    tests = [f"{FUNCTIONAL_TEST.name}::{selector}" for selector in task.review.tests]
    command = f"exec {runner} " + shlex.join(["-rA", "--tb=short", *tests])
    inputs = {
        TASK_SPEC: yaml.safe_dump(config, sort_keys=False),
        TEST_RUNNER: f"{setup}\n{command}\n",
        FUNCTIONAL_TEST: reviewed_test_module(contents[2], task.review.tests),
    }
    if task.review.conftest_digest is not None:
        path = task.path / CONFTEST
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"Review requires a regular {CONFTEST} file")
        fixture = path.read_text(encoding="utf-8")
        if sha256(fixture.encode("utf-8")).hexdigest() != task.review.conftest_digest:
            raise ValueError(f"Reviewed {CONFTEST} changed")
        inputs[CONFTEST] = fixture
    return inputs


def patch_only_files(task):
    tests = task.path / TESTS
    runner = task.path / TEST_RUNNER
    spec = task.path / TASK_SPEC
    if not tests.is_dir() or not runner.is_file():
        raise ValueError("Reviewed patch-only tasks require tests/ and run-tests.sh")
    entries = [spec, runner, tests, *tests.rglob("*")]
    if any(path.is_symlink() or not (path.is_dir() or path.is_file()) for path in entries):
        raise ValueError("Task prompts and checks must be regular files inside the task")
    if any(path.name.lower() in ACTIVE_CHECKS for path in entries):
        raise ValueError("Task requires a reviewed functional check entry")
    if load_mapping(spec).get("category") != "bug-fix":
        raise ValueError("Reviewed patch-only tasks require category: bug-fix")
    return [path for path in entries if path.is_file()]


def grading_fingerprint(task):
    if task.review is not None:
        entries = {str(path): sha256(text.encode("utf-8")).hexdigest() for path, text in task.reviewed_inputs.items()}
        entries[str(COMPOSE)] = task.review.input_digest
    else:
        entries = {}
        for path in patch_only_files(task):
            with path.open("rb") as stream:
                entries[str(path.relative_to(task.path))] = file_digest(stream, "sha256").hexdigest()
    return sha256(json.dumps(entries, sort_keys=True).encode("utf-8")).hexdigest()


def verify_task_inputs(task):
    if task.review is not None:
        if reviewed_task_inputs(task) != task.reviewed_inputs:
            raise ValueError("Reviewed inputs changed after selection")
    elif grading_fingerprint(task) != task.grading_fingerprint:
        raise ValueError("Grading inputs changed after selection")


def stage_task(task, dataset, compose, files):
    verify_task_inputs(task)
    target = dataset / task.name
    target.mkdir(parents=True)
    if task.review is None:
        files = files | {TASK_SPEC, TEST_RUNNER, TESTS}
    elif any(path == TASK_SPEC or path == TEST_RUNNER or path.is_relative_to(TESTS) for path in files):
        raise ValueError("Reviewed tasks must stage their checks through the review catalog")
    for relative in sorted(files):
        source, destination = task.path / relative, target / relative
        if source.is_dir():
            shutil.copytree(source, destination, dirs_exist_ok=True)
        else:
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, destination)
    for relative, content in task.reviewed_inputs.items():
        destination = target / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(content, encoding="utf-8")
        if relative == TEST_RUNNER:
            destination.chmod(0o755)
    (target / COMPOSE).write_text(yaml.safe_dump(compose, sort_keys=False), encoding="utf-8")


def stage_transformed(task, baseline_dataset, transformed_dataset):
    target = transformed_dataset / task.name
    shutil.copytree(baseline_dataset / task.name, target)
    path = target / COMPOSE
    compose = load_mapping(path)
    compose["services"]["client"]["image"] = task.transform["image"]
    path.write_text(yaml.safe_dump(compose, sort_keys=False), encoding="utf-8")
