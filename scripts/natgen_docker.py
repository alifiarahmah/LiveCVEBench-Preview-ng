#!/usr/bin/env python3
"""Apply NatGen to application source in Docker images or task build contexts."""

import argparse
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass
import difflib
import fnmatch
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import uuid

import yaml

import natgen_transform as adapter


ROOT = Path(__file__).resolve().parent.parent
COMMON_ROOTS = ("/app", "/workspace", "/src", "/var/www/html", "/opt/app")
INTERPRETED = {".js", ".php", ".py", ".rb"}
BUILD_MARKERS = {
    "CMakeLists.txt", "Cargo.toml", "Makefile", "go.mod", "pom.xml",
    "build.gradle", "build.gradle.kts", "webpack.config.js",
    "vite.config.js", "vite.config.ts", "tsconfig.json",
}
REPOSITORY_TEST_DIRS = {"test", "tests"}
ALWAYS_EXCLUDE_DIRS = {".git", ".hg", ".svn", "__pycache__", ".venv", "venv"}
PROFILE_KEYS = {
    "service", "image", "source_roots", "include_dirs", "exclude", "rebuild", "rebuild_workdir",
    "smoke",
}
COMPOSE_FILES = ("compose.yaml", "compose.yml", "docker-compose.yaml", "docker-compose.yml")


@dataclass
class SourceTree:
    root: PurePosixPath
    directory: Path
    files: dict[PurePosixPath, tuple[int, int, int]]
    has_build_markers: bool


class ConfigurationNeeded(Exception):
    """A profile is required to resolve the task."""


class CommandFailed(Exception):
    """A subprocess exited unsuccessfully or timed out."""

    def __init__(self, command, detail):
        self.detail = detail
        super().__init__(f"{command[0]} {command[1]}: {detail}")


def command(args, log, timeout, *, stdout_file=None, allow_missing=False, env=None):
    with log.open("ab") as output:
        output.write(f"$ {json.dumps(args)}\n".encode())
        output.flush()
        try:
            result = subprocess.run(
                args, stdout=stdout_file if stdout_file is not None else subprocess.PIPE,
                stderr=subprocess.PIPE, timeout=timeout, check=False, env=env,
            )
        except subprocess.TimeoutExpired as error:
            output.write((error.stderr or b"") + b"\nTimed out\n")
            raise CommandFailed(args, f"timed out after {timeout}s") from error
        if result.stdout is not None:
            output.write(result.stdout)
        output.write(result.stderr)
    if result.returncode:
        detail = result.stderr.decode(errors="replace").strip()
        if allow_missing and "could not find the file" in detail.lower():
            return None
        raise CommandFailed(args, detail or f"exit {result.returncode}")
    return result.stdout if result.stdout is not None else b""


def load_mapping(path):
    data = yaml.safe_load(path.read_text())
    if not isinstance(data, dict):
        raise ConfigurationNeeded(f"{path.name} must contain a mapping")
    return data


def container_path(value, field):
    path = PurePosixPath(value)
    if not path.is_absolute() or path.anchor != "/" or len(path.parts) < 2 or ".." in path.parts:
        raise ConfigurationNeeded(f"{field} must use absolute image directories below /")
    if any(c in value for c in ("\n", "\r", "\0")):
        raise ConfigurationNeeded(f"Invalid {field} path")
    return str(path)


def profile_for(profiles, name, repository_source=False, *, discover_roots=False):
    profile = profiles.get(name, {})
    if not isinstance(profile, dict) or profile.keys() - PROFILE_KEYS:
        raise ConfigurationNeeded("Unknown or invalid profile fields")
    for key in ("service", "image", "rebuild_workdir"):
        if key in profile and (not isinstance(profile[key], str) or not profile[key]):
            raise ConfigurationNeeded(f"{key} must be a nonempty string")
    if "image" in profile and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9./:@_-]*", profile["image"]):
        raise ConfigurationNeeded("image must be a Docker image reference")
    for key in ("source_roots", "include_dirs", "exclude", "rebuild", "smoke"):
        if key in profile and (
            not isinstance(profile[key], list)
            or not all(isinstance(word, str) and word for word in profile[key])
            or (key in {"source_roots", "smoke"} and not profile[key])
        ):
            raise ConfigurationNeeded(f"{key} must be a list of nonempty strings")
    profile = profile.copy()
    if repository_source and not discover_roots and "source_roots" not in profile:
        raise ConfigurationNeeded("Set source_roots in the task profile for --repository-source")
    if "source_roots" in profile:
        roots = [container_path(root, "source_roots") for root in profile["source_roots"]]
        if any(a == b or a in PurePosixPath(b).parents
               for i, a in enumerate(map(PurePosixPath, roots))
               for j, b in enumerate(map(PurePosixPath, roots)) if i != j):
            raise ConfigurationNeeded("source_roots must not overlap")
        if repository_source and any(
            ALWAYS_EXCLUDE_DIRS.intersection(PurePosixPath(root).parts) for root in roots
        ):
            raise ConfigurationNeeded("source_roots cannot select metadata or environment directories")
        profile["source_roots"] = roots
    if "include_dirs" in profile:
        if not repository_source:
            raise ConfigurationNeeded("include_dirs requires --repository-source")
        if "source_roots" not in profile:
            raise ConfigurationNeeded("Set source_roots when using include_dirs")
        included = []
        for value in profile["include_dirs"]:
            path = PurePosixPath(container_path(value, "include_dirs"))
            root = next((root for root in roots if PurePosixPath(root) in path.parents), None)
            if root is None:
                raise ConfigurationNeeded(f"include_dirs must be under a source root: {path}")
            if ALWAYS_EXCLUDE_DIRS.intersection(path.relative_to(root).parts):
                raise ConfigurationNeeded(f"include_dirs cannot opt in metadata or environment directories: {path}")
            included.append(str(path))
        profile["include_dirs"] = list(dict.fromkeys(included))
    if "rebuild_workdir" in profile:
        if not profile.get("rebuild"):
            raise ConfigurationNeeded("rebuild_workdir requires a rebuild command")
        profile["rebuild_workdir"] = container_path(profile["rebuild_workdir"], "rebuild_workdir")
    if "smoke" in profile and not profile["smoke"][0].startswith("/"):
        raise ConfigurationNeeded("smoke must start with an absolute executable path")
    return profile


def local_path(parent, value):
    if not isinstance(value, str) or "$" in value:
        raise ConfigurationNeeded("Build paths must be static local paths")
    path = (parent / value).resolve()
    if not path.is_relative_to(parent):
        raise ConfigurationNeeded("Build paths must stay inside the task directory")
    return path


def describe_task(task, profile):
    if "image" in profile:
        return {"image": profile["image"]}

    compose = next((task / name for name in COMPOSE_FILES if (task / name).is_file()), None)
    if compose is None:
        build = "."
        service = None
    else:
        services = load_mapping(compose).get("services")
        if not isinstance(services, dict) or not services:
            raise ConfigurationNeeded("Compose services are missing")
        build_services = [
            name for name, config in services.items()
            if isinstance(config, dict) and "build" in config
        ]
        service = profile.get("service")
        if service is None:
            if "client" in build_services:
                service = "client"
            elif len(build_services) == 1:
                service = build_services[0]
            elif len(services) == 1:
                service = next(iter(services))
            else:
                raise ConfigurationNeeded("Set service to select the application image")
        config = services.get(service)
        if not isinstance(config, dict):
            raise ConfigurationNeeded(f"Compose service {service!r} is missing")
        build = config.get("build")
        if build is None:
            image = config.get("image")
            if isinstance(image, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9./:@_-]*", image):
                return {"service": service, "image": image}
            raise ConfigurationNeeded("Set image to a trusted prebuilt image")

    if isinstance(build, str):
        build = {"context": build}
    if not isinstance(build, dict) or build.keys() - {"context", "dockerfile", "args"}:
        raise ConfigurationNeeded("Use a prebuilt image for this Compose build configuration")
    context = local_path(task, build.get("context", "."))
    dockerfile = local_path(context, build.get("dockerfile", "Dockerfile"))
    if not context.is_dir() or not dockerfile.is_file():
        raise ConfigurationNeeded("Build context or Dockerfile is missing")
    build_args = build.get("args", {})
    if not isinstance(build_args, dict):
        raise ConfigurationNeeded("Compose build arguments must be a mapping")
    resolved = {}
    for key, value in build_args.items():
        if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", key):
            raise ConfigurationNeeded("Invalid Compose build argument name")
        if value is None:
            if key in os.environ:
                resolved[key] = os.environ[key]
            continue
        value = str(value)
        env_ref = re.fullmatch(r"\$\{([A-Za-z_][A-Za-z_0-9]*):-([^}]*)\}", value)
        if env_ref:
            value = os.environ.get(env_ref[1]) or env_ref[2]
        elif "$" in value:
            raise ConfigurationNeeded("Use a prebuilt image for interpolated build arguments")
        resolved[key] = value
    return {
        "service": service, "context": str(context), "dockerfile": str(dockerfile),
        "args": resolved,
    }


@contextmanager
def managed_container(docker, image, entrypoint="/bin/true", argv=()):
    name = f"natgen-{uuid.uuid4().hex}"
    docker(
        "create", "--name", name, "--network", "none", "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges", "--entrypoint", entrypoint, image, *argv,
    )
    try:
        yield name
    finally:
        docker("rm", "-f", "-v", name, timeout=30)


def source_exclusion(path, root, include_dirs, excluded_dirs, exclude_patterns):
    if any(fnmatch.fnmatchcase(path.as_posix(), pattern) for pattern in exclude_patterns):
        return "profile_exclusion"
    blocked = [root / parent for parent in path.parents if parent.name in excluded_dirs]
    if any(folder.name in ALWAYS_EXCLUDE_DIRS for folder in blocked):
        return "default_exclusion"
    if blocked and not any(
        folder in (root / path).parents
        and all(parent == folder or parent in folder.parents for parent in blocked)
        for folder in include_dirs
    ):
        return "default_exclusion"
    return None


def report_file(coverage, path, status, transformations=(), reason=None):
    if coverage is not None:
        entry = {"file": str(path), "status": status, "transformations": list(transformations)}
        if reason is not None:
            entry["reason"] = reason
        coverage.append(entry)


def source_tree(docker, container, root, destination, profile, coverage):
    """Copy supported regular files without unpacking links or special files."""
    metadata = {}
    has_build_markers = False
    root = PurePosixPath(root)
    include_dirs = {
        path for path in map(PurePosixPath, profile.get("include_dirs", []))
        if root in path.parents
    }
    missing_includes = set(include_dirs)
    excluded_dirs = adapter.SKIP_DIRS
    if coverage is not None:
        excluded_dirs = (excluded_dirs - REPOSITORY_TEST_DIRS) | ALWAYS_EXCLUDE_DIRS
    with tempfile.TemporaryFile() as raw:
        if docker("cp", f"{container}:{root}/.", "-", stdout_file=raw, allow_missing=True) is None:
            return None
        raw.seek(0)
        with tarfile.open(fileobj=raw, mode="r|*") as archive:
            for member in archive:
                path = PurePosixPath(member.name)
                if path.is_absolute() or ".." in path.parts:
                    raise ConfigurationNeeded("Source archive contains an invalid path")
                if not path.parts:
                    continue
                image_path = root / path
                if missing_includes:
                    if member.isdir():
                        missing_includes.discard(image_path)
                    missing_includes.difference_update(image_path.parents)
                if member.isdir():
                    continue
                reason = source_exclusion(
                    path, root, include_dirs, excluded_dirs, profile.get("exclude", []),
                )
                if reason is None and not member.isfile():
                    reason = "unsupported_file_kind"
                if reason is not None:
                    report_file(coverage, image_path, "skipped", reason=reason)
                    continue
                if path.name in BUILD_MARKERS or path.suffix in {".ts", ".tsx"}:
                    has_build_markers = True
                if not adapter.detect_language(path):
                    report_file(coverage, image_path, "skipped", reason="unsupported_extension")
                    continue
                if member.size > adapter.MAX_FILE_BYTES:
                    report_file(coverage, image_path, "skipped", reason="file_too_large")
                    continue
                if path in metadata:
                    raise ConfigurationNeeded("Source archive contains duplicate files")
                stream = archive.extractfile(member)
                assert stream is not None
                local = destination / path
                local.parent.mkdir(parents=True, exist_ok=True)
                local.write_bytes(stream.read())
                metadata[path] = (member.mode & 0o777, member.uid, member.gid)
    if missing_includes:
        paths = ", ".join(map(str, sorted(missing_includes)))
        raise ConfigurationNeeded(f"include_dirs not found in the image: {paths}")
    return SourceTree(root, destination, metadata, has_build_markers)


def select_sources(docker, container, workdir, directory, profile, coverage):
    def collect(roots, *, allow_empty=False):
        selected = []
        for index, root in enumerate(roots):
            path = directory / f"root-{uuid.uuid4().hex[:8]}-{index}"
            entries = [] if coverage is not None else None
            result = source_tree(docker, container, root, path, profile, entries)
            if result is not None and (result.files or allow_empty):
                selected.append(result)
                if coverage is not None:
                    coverage.extend(entries)
        return selected

    if "source_roots" in profile:
        roots = profile["source_roots"]
        selected = collect(roots, allow_empty=coverage is not None)
        if len(selected) != len(roots):
            missing = ", ".join(sorted(set(roots) - {str(tree.root) for tree in selected}))
            if coverage is not None:
                raise ConfigurationNeeded(f"Source roots not found in the image: {missing}")
            raise ConfigurationNeeded(f"No supported source files under {missing}")
        return selected

    # An image's declared working directory is the strongest discovery hint.
    if workdir and workdir != "/":
        selected = collect([container_path(workdir, "image WorkingDir")])
        if selected:
            return selected
    selected = collect([root for root in COMMON_ROOTS if root != workdir])
    if len(selected) == 1:
        return selected
    if selected:
        raise ConfigurationNeeded("Set source_roots to resolve: " + ", ".join(str(tree.root) for tree in selected))
    raise ConfigurationNeeded("No supported source root found; set source_roots")


def build_overlay(directory, selected, seed, transforms, coverage):
    records = []
    diff = []
    rebuild_needed = False
    context = directory / "build"
    context.mkdir()
    with tarfile.open(context / "overlay.tar", mode="w") as overlay:
        for tree in selected:
            for rel, (mode, uid, gid) in sorted(tree.files.items()):
                path = tree.directory / rel
                destination = tree.root / rel
                language = adapter.detect_language(path)
                transformed, record, reason = adapter.transform_file_with_reason(
                    path, language, seed, transforms,
                )
                if record is None:
                    status = "unchanged" if reason == "no_applicable_edit" else "skipped"
                    report_file(coverage, destination, status, reason=reason)
                    continue
                if rel.suffix.lower() not in INTERPRETED or tree.has_build_markers:
                    rebuild_needed = True
                data = transformed.encode("utf-8")
                entry = tarfile.TarInfo(destination.relative_to("/").as_posix())
                entry.mode, entry.uid, entry.gid, entry.size = mode, uid, gid, len(data)
                overlay.addfile(entry, io.BytesIO(data))
                record["file"] = str(destination)
                records.append(record)
                report_file(coverage, destination, "changed", record["transformations"])
                diff.extend(difflib.unified_diff(
                    path.read_bytes().decode("utf-8").splitlines(keepends=True),
                    transformed.splitlines(keepends=True),
                    f"a{destination}", f"b{destination}",
                ))
    (directory / "changes.diff").write_bytes("".join(diff).encode("utf-8"))
    return records, context, rebuild_needed


def rebuild_instruction(profile):
    rebuild = profile.get("rebuild")
    if not rebuild:
        return ""
    if "rebuild_workdir" in profile:
        rebuild = [
            "/bin/sh", "-c", 'cd "$1" && shift && exec "$@"', "natgen",
            profile["rebuild_workdir"], *rebuild,
        ]
    return "RUN " + json.dumps(rebuild) + "\n"


def process_task(plan, profile, directory, args, *, reserve_image=None):
    log = directory / "docker.log"
    if not adapter.PARSER.is_file():
        raise ConfigurationNeeded(f"Build or install the tree-sitter parser at {adapter.PARSER}")

    def docker(*words, timeout=args.build_timeout, **options):
        return command(["docker", *words], log, timeout, **options)

    if reserve_image is None:
        run_id = uuid.uuid4().hex[:16]
        baseline = f"natgen-local:baseline-{run_id}"
    else:
        baseline = reserve_image("natgen-base")
    try:
        if "image" in plan:
            # Anchor the already available image to a local tag for this run.
            docker("image", "tag", plan["image"], baseline)
        else:
            build_args = [flag for k in plan["args"] for flag in ("--build-arg", k)]
            docker(
                "build", "--network=none", "--tag", baseline, "--file", plan["dockerfile"],
                *build_args, plan["context"], env={**os.environ, **plan["args"]},
            )
    except CommandFailed as error:
        return {"status": "build-failed", "reason": str(error)}

    try:
        image_info = json.loads(docker("image", "inspect", baseline))[0]
        workdir = image_info["Config"].get("WorkingDir") or ""
        if image_info["Os"] != "linux":
            raise ConfigurationNeeded("Only Linux container images are supported")
        coverage = [] if args.repository_source else None
        try:
            with managed_container(docker, baseline) as container:
                selected = select_sources(
                    docker, container, workdir, directory, profile, coverage,
                )
            records, context, rebuild_needed = build_overlay(
                directory, selected, args.seed, args.transform, coverage,
            )
        finally:
            # Extracted source is staging data. Keep the diff and manifest.
            for path in directory.glob("root-*"):
                shutil.rmtree(path)
        report = {
            "baseline_image_id": image_info["Id"],
            "source_roots": [str(tree.root) for tree in selected],
            "files_transformed": len(records),
            "files": records,
        }
        if coverage is not None:
            coverage.sort(key=lambda entry: entry["file"])
            write_json(directory / "coverage.json", coverage)
            counts = Counter(entry["status"] for entry in coverage)
            report["coverage_file"] = "coverage.json"
            report["coverage_counts"] = {
                status: counts[status] for status in ("changed", "unchanged", "skipped")
            }
        if not records:
            return {**report, "status": "unchanged"}
        if args.transform_only:
            return {**report, "status": "transformed"}
        if rebuild_needed and "rebuild" not in profile:
            return {
                **report, "status": "configuration-needed",
                "reason": "Set rebuild for compiled or bundled code, or [] for directly loaded files",
            }
        (context / "Dockerfile").write_text(
            f"ARG BASE_IMAGE={baseline}\n"
            "FROM ${BASE_IMAGE}\nADD overlay.tar /\n" + rebuild_instruction(profile)
        )
        image = f"natgen-local:transformed-{run_id}" if reserve_image is None else reserve_image("transformed")
        try:
            docker(
                "build", "--network=none", "--build-arg", f"BASE_IMAGE={baseline}",
                "--tag", image, str(context),
            )
        except CommandFailed as error:
            return {**report, "status": "build-failed", "reason": str(error)}
        report["image"] = image
        report["image_id"] = docker("image", "inspect", "--format", "{{.Id}}", image).decode().strip()
        if "smoke" not in profile:
            return {**report, "status": "built-unverified"}
        try:
            results = []
            for tag in (baseline, image):
                entrypoint, *argv = profile["smoke"]
                with managed_container(docker, tag, entrypoint, argv) as container:
                    results.append(docker(
                        "start", "--attach", container, timeout=args.smoke_timeout,
                    ))
        except CommandFailed as error:
            return {**report, "status": "validation-failed", "reason": str(error)}
        if results[0] != results[1]:
            return {**report, "status": "validation-failed", "reason": "Functional check stdout differs"}
        return {**report, "status": "validated"}
    finally:
        if reserve_image is None:
            docker("image", "rm", baseline)


def write_json(path, data):
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, default=ROOT / "tasks/LiveCVEBench-verified")
    parser.add_argument("--task", help="Task directory name; omit to process all tasks")
    parser.add_argument("--profiles", type=Path, help="YAML file keyed by task directory name")
    parser.add_argument(
        "--repository-source", action="store_true",
        help="Scan configured source_roots, include application tests, and report per-file coverage",
    )
    parser.add_argument("--output", type=Path, default=ROOT / "runs/natgen")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--discover-only", action="store_true", help="Inspect the task configs without Docker")
    modes.add_argument("--transform-only", action="store_true", help="Extract and transform without building a derived image")
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument(
        "--transform", action="append", choices=adapter.TRANSFORM_NAMES,
        help="Repeat to select transforms; defaults to all in repository mode and operand_swap otherwise",
    )
    parser.add_argument("--build-timeout", type=int, default=1800, metavar="SECONDS")
    parser.add_argument("--smoke-timeout", type=int, default=60, metavar="SECONDS")
    args = parser.parse_args()
    defaults = adapter.TRANSFORM_NAMES if args.repository_source else ("operand_swap",)
    args.transform = list(dict.fromkeys(args.transform or defaults))
    if not 0 <= args.seed <= 2**32 - 1 or min(args.build_timeout, args.smoke_timeout) < 1:
        parser.error("Seed must be an unsigned 32-bit integer and timeouts must be positive")
    dataset = args.dataset.resolve()
    if not dataset.is_dir():
        parser.error(f"Dataset directory does not exist: {dataset}")
    tasks = sorted(
        p for p in dataset.iterdir() if p.is_dir() and not p.is_symlink()
        and ((p / "Dockerfile").is_file() or any((p / f).is_file() for f in COMPOSE_FILES))
    )
    if args.task:
        tasks = [task for task in tasks if task.name == args.task]
    if not tasks:
        parser.error("No matching Docker tasks")
    try:
        profiles = load_mapping(args.profiles) if args.profiles else {}
    except (ConfigurationNeeded, OSError, yaml.YAMLError) as error:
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
        if directory is not None:
            directory.mkdir()
        try:
            profile = profile_for(profiles, task.name, args.repository_source)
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
            write_json(directory / "manifest.json", result)
            write_json(run / "summary.json", reports)
            print(f"{task.name}: {result['status']}", file=sys.stderr)
    print(json.dumps(reports, indent=2))
    return 0 if all(report["status"] in good for report in reports) else 1


if __name__ == "__main__":
    sys.exit(main())
