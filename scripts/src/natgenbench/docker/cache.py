"""Local store for validated image IDs and their transformation evidence."""

from contextlib import contextmanager
import fcntl
from functools import cache
from hashlib import file_digest, sha256
from importlib.metadata import version
import json
from pathlib import Path
import shutil
import sys

from ..config import ROOT
from ..transform.languages import NATGEN, PARSER, TRANSFORM_NAMES
from ..utils.docker import image_id
from ..utils.fs import read_json, write_json_atomic
from ..utils.process import CommandFailed, ConfigurationNeeded, command


CACHE_ROOT = ROOT / "runs/natgen-bench/.variant-cache"
ARTIFACTS = ("changes.diff", "coverage.json")


def digest(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def content_hash(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


@cache
def implementation_digest():
    package = Path(__file__).resolve().parents[1]
    files = [PARSER]
    for directory in (package / "docker", package / "transform", package / "utils", NATGEN / "src/data_preprocessors"):
        files.extend(directory.rglob("*.py"))
    return digest({
        "files": {str(path.relative_to(ROOT)): content_hash(path) for path in files},
        "runtime": [sys.version, version("tree-sitter"), version("numpy")],
    })


def recipe(task, profile, fixture):
    scope = "affected-files" if "affected_files" in profile else "repository"
    return digest([implementation_digest(), task.name, task.grading_fingerprint, profile,
                   scope, TRANSFORM_NAMES, 0, fixture])


def baseline_identity(task, log):
    tag = task.baseline_image
    fmt = '{{.Id}} {{.Os}}/{{.Architecture}}{{with index . "Variant"}}/{{.}}{{end}}'
    info = command(["docker", "image", "inspect", "--format", fmt, tag],
                   log, 30).decode().split()
    identifier, platform = info
    if identifier != task.baseline_id:
        raise ConfigurationNeeded("Baseline image changed during preparation")
    try:
        selected = command(["docker", "image", "inspect", "--platform", platform, "--format", "{{.Id}}", tag],
                           log, 30).decode().strip()
    except CommandFailed as error:
        if not any(text in error.detail.lower() for text in ("unknown flag", "requires api", "minimum api",
                                                              "does not support", "not supported")):
            raise
        selected = identifier
    return {"platform": platform, "digest": selected}


@contextmanager
def entry_lock(root, key):
    entry = root / key
    entry.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (entry / "lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield entry


def restore(entry, directory, reserve_image, log):
    index = read_json(entry / "entry.json")
    payload = index.get("payload")
    if not isinstance(payload, dict) or index.get("digest") != digest(payload) or payload.get("key") != entry.name:
        return None
    report = payload["manifest"]
    if report.get("status") != "validated":
        return None
    try:
        for name in ARTIFACTS:
            if content_hash(entry / name) != payload["files"][name]:
                return None
        identifier = image_id(f"natgen-cache:{entry.name}", log)
    except (FileNotFoundError, CommandFailed):
        return None
    if identifier != report["image_id"]:
        return None
    tag = reserve_image("transformed")
    command(["docker", "image", "tag", identifier, tag], log, 30)
    for name in ARTIFACTS:
        shutil.copyfile(entry / name, directory / name)
    return {**report, "image": tag}


def publish(entry, directory, report, log):
    if report["status"] != "validated":
        return
    hashes = {}
    for name in ARTIFACTS:
        shutil.copyfile(directory / name, entry / name)
        hashes[name] = content_hash(entry / name)
    manifest = {k: v for k, v in report.items() if k not in ("image", "phase_seconds")}
    payload = {"key": entry.name, "manifest": manifest, "files": hashes}
    command(["docker", "image", "tag", report["image_id"], f"natgen-cache:{entry.name}"], log, 30)
    write_json_atomic(entry / "entry.json", {"payload": payload, "digest": digest(payload)})
