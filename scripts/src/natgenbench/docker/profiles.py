"""Validate task profiles and resolve the image a task builds or references."""

import os
from pathlib import Path, PurePosixPath
import re

from ..config import INCOMPLETE_DESCRIPTION_SUFFIX, NO_DESCRIPTION_SUFFIX
from ..utils.fs import load_mapping
from ..utils.process import ConfigurationNeeded
from ..transform.languages import SKIP_DIRS


COMPOSE_FILES = ("compose.yaml", "compose.yml", "docker-compose.yaml", "docker-compose.yml")
ALWAYS_EXCLUDE_DIRS = {".git", ".hg", ".svn", "__pycache__", ".venv", "venv"}
PROFILE_KEYS = {
    "service", "image", "source_roots", "include_dirs", "exclude", "rebuild", "rebuild_workdir",
    "smoke", "affected_files",
}
IMAGE_REFERENCE = re.compile(r"[A-Za-z0-9][A-Za-z0-9./:@_-]*")
CVE_TASK_ID = re.compile(
    rf"cve-\d{{4}}-\d+(?:{NO_DESCRIPTION_SUFFIX}|{INCOMPLETE_DESCRIPTION_SUFFIX})?", re.IGNORECASE,
)
AFFECTED_FILES_REQUIRED = "Set source_roots and reviewed affected_files in the task profile"


def container_path(value, field):
    path = PurePosixPath(value)
    if not path.is_absolute() or path.anchor != "/" or len(path.parts) < 2 or ".." in path.parts:
        raise ConfigurationNeeded(f"{field} must use absolute image directories below /")
    if any(c in value for c in ("\n", "\r", "\0")):
        raise ConfigurationNeeded(f"Invalid {field} path")
    return str(path)


def local_path(parent, value):
    if not isinstance(value, str) or "$" in value:
        raise ConfigurationNeeded("Build paths must be static local paths")
    path = (parent / value).resolve()
    if not path.is_relative_to(parent):
        raise ConfigurationNeeded("Build paths must stay inside the task directory")
    return path


def profile_for(profiles, name, repository_source=False, *, discover_roots=False, allow_incomplete=False):
    profile = profiles.get(name, {})
    if not isinstance(profile, dict) or profile.keys() - PROFILE_KEYS:
        raise ConfigurationNeeded("Unknown or invalid profile fields")
    for key in ("service", "image", "rebuild_workdir"):
        if key in profile and (not isinstance(profile[key], str) or not profile[key]):
            raise ConfigurationNeeded(f"{key} must be a nonempty string")
    if "image" in profile and not IMAGE_REFERENCE.fullmatch(profile["image"]):
        raise ConfigurationNeeded("image must be a Docker image reference")
    for key in ("source_roots", "include_dirs", "exclude", "rebuild", "smoke", "affected_files"):
        if key in profile and (
            not isinstance(profile[key], list)
            or not all(isinstance(word, str) and word for word in profile[key])
            or (key in {"source_roots", "smoke", "affected_files"} and not profile[key])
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
            PurePosixPath(root).name in ALWAYS_EXCLUDE_DIRS for root in roots
        ):
            raise ConfigurationNeeded("source_roots cannot select metadata or environment directories")
        profile["source_roots"] = roots
    if "affected_files" in profile:
        if "source_roots" not in profile:
            if not allow_incomplete:
                raise ConfigurationNeeded("Set source_roots when using affected_files")
            return profile
        roots = [PurePosixPath(root) for root in profile["source_roots"]]
        affected = []
        for value in profile["affected_files"]:
            path = PurePosixPath(container_path(value, "affected_files"))
            if str(path) != value or any(char in value for char in "*?[]"):
                raise ConfigurationNeeded(f"affected_files requires exact, normalized paths: {value}")
            if not any(root in path.parents for root in roots):
                raise ConfigurationNeeded(f"affected_files must be under a source root: {path}")
            affected.append(str(path))
        if len(affected) != len(set(affected)):
            raise ConfigurationNeeded("affected_files must not contain duplicate paths")
        profile["affected_files"] = sorted(affected)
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


def describe_task(task, profile):
    """Return the image reference or build plan for a task directory."""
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
            if isinstance(image, str) and IMAGE_REFERENCE.fullmatch(image):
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


__all__ = [
    "ALWAYS_EXCLUDE_DIRS", "COMPOSE_FILES", "PROFILE_KEYS", "SKIP_DIRS",
    "container_path", "describe_task", "local_path", "profile_for",
]
