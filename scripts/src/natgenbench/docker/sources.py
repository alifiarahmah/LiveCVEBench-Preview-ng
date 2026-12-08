"""Extract supported source files from a container image."""

from dataclasses import dataclass
import fnmatch
from pathlib import Path, PurePosixPath
import tarfile
import tempfile
import uuid

from ..utils.process import ConfigurationNeeded
from ..transform import detect_language
from ..transform.languages import MAX_AFFECTED_FILE_BYTES, MAX_FILE_BYTES, SKIP_DIRS
from .profiles import ALWAYS_EXCLUDE_DIRS, container_path


COMMON_ROOTS = ("/app", "/workspace", "/src", "/var/www/html", "/opt/app")
BUILD_MARKERS = {
    "CMakeLists.txt", "Cargo.toml", "Makefile", "go.mod", "pom.xml",
    "build.gradle", "build.gradle.kts", "webpack.config.js",
    "vite.config.js", "vite.config.ts", "tsconfig.json",
}
REPOSITORY_TEST_DIRS = {"test", "tests"}
UNAVAILABLE_TARGET_REASONS = {
    "missing_affected_file", "missing_source_root", "profile_exclusion", "default_exclusion", "unsupported_file_kind",
}
OMITTED_REASONS = {"no_applicable_edit", "parse_error"}


@dataclass
class SourceTree:
    root: PurePosixPath
    directory: Path
    files: dict[PurePosixPath, tuple[int, int, int]]
    has_build_markers: bool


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


def report_file(coverage, path, status, transformations=(), reason=None, attempts=None):
    if coverage is not None:
        entry = {"file": str(path), "status": status, "transformations": list(transformations)}
        if reason is not None:
            entry["reason"] = reason
        if attempts is not None:
            entry["attempts"] = attempts
        coverage.append(entry)


def source_tree(docker, container, root, destination, profile, coverage):
    """Copy supported regular files without unpacking links or special files."""
    metadata = {}
    has_build_markers = False
    root = PurePosixPath(root)
    targets = None
    if "affected_files" in profile:
        targets = {path for path in map(PurePosixPath, profile["affected_files"]) if root in path.parents}
    missing_targets = set(targets or ())
    include_dirs = {
        path for path in map(PurePosixPath, profile.get("include_dirs", []))
        if root in path.parents
    }
    missing_includes = set(include_dirs)
    excluded_dirs = SKIP_DIRS
    if coverage is not None:
        excluded_dirs = (excluded_dirs - REPOSITORY_TEST_DIRS) | ALWAYS_EXCLUDE_DIRS
    with tempfile.TemporaryFile() as raw:
        if docker("cp", f"{container}:{root}/.", "-", stdout_file=raw, allow_missing=True) is None:
            if targets is None:
                return None
            for path in sorted(targets):
                report_file(coverage, path, "skipped", reason="missing_source_root")
            return SourceTree(root, destination, metadata, has_build_markers)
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
                targeted = targets is None or image_path in targets
                if targets is not None and targeted:
                    if image_path not in missing_targets:
                        raise ConfigurationNeeded(f"Source archive contains duplicate affected file: {image_path}")
                    missing_targets.remove(image_path)
                if member.isdir() and (targets is None or not targeted):
                    continue
                build_marker = path.name in BUILD_MARKERS or path.suffix in {".ts", ".tsx"}
                if not targeted and not build_marker:
                    continue
                reason = source_exclusion(
                    path, root, include_dirs, {".git", ".hg", ".svn"} if targets is not None and targeted else excluded_dirs,
                    profile.get("exclude", []),
                )
                if reason is None and not member.isfile():
                    reason = "unsupported_file_kind"
                if reason is not None:
                    if targeted:
                        report_file(coverage, image_path, "skipped", reason=reason)
                    continue
                if build_marker:
                    has_build_markers = True
                if not targeted:
                    continue
                if not detect_language(path):
                    report_file(coverage, image_path, "skipped", reason="unsupported_extension")
                    continue
                limit = MAX_AFFECTED_FILE_BYTES if targets is not None else MAX_FILE_BYTES
                if member.size > limit:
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
    for path in sorted(missing_targets):
        report_file(coverage, path, "skipped", reason="missing_affected_file")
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
