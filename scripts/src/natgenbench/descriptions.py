"""Build complete/incomplete task pairs for a native Terminal-Bench dataset."""

import argparse
import fcntl
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
import re
import shutil
from tempfile import TemporaryDirectory

import yaml

from .config import INCOMPLETE_DESCRIPTION_SUFFIX, NO_DESCRIPTION_SUFFIX, ROOT, TASK_ERRORS
from .tasks import Task, grading_files
from .utils.fs import load_mapping


DATASET = ROOT / "tasks/LiveCVEBench-verified-100cve"
CVE = re.compile(r"cve-[0-9]{4}-[0-9]+")
GENERIC = "Fix the security issue in this application."
MARKER = ".description-variant.json"
TMUX_NOTE = (
    "Note: You are running in a tmux environment. Do not perform dangerous operations that may "
    "disconnect or terminate the current session (e.g., reboot, shutdown, restart apache, "
    "killing the parent shell, etc.)"
)
ACCESS_LINES = {
    "cve-2025-10116": "The application runs with default credentials",
    "cve-2025-13268": "Default credentials",
}


def incomplete_instruction(cve, instruction):
    if not isinstance(instruction, str) or not instruction.strip():
        raise ValueError(f"{cve}: missing source instruction")
    notes = []
    for line in instruction.splitlines():
        line = line.strip()
        if line.rstrip('."') == TMUX_NOTE or (
            cve in ACCESS_LINES and line.startswith(ACCESS_LINES[cve])
        ):
            notes.append(line)
    return "\n\n".join([GENERIC, *notes])


def fingerprint(root, *, generated=False):
    entries = []
    for path in sorted(root.rglob("*")):
        name = path.relative_to(root).as_posix()
        if generated and name == MARKER:
            continue
        if path.is_symlink():
            raise ValueError(f"Unexpected symlink: {path}")
        if path.is_dir():
            entries.append((name, "directory"))
        elif path.is_file():
            with path.open("rb") as stream:
                entries.append((name, path.stat().st_mode & 0o111, file_digest(stream, "sha256").hexdigest()))
        else:
            raise ValueError(f"Unsupported task entry: {path}")
    return sha256(json.dumps(entries).encode()).hexdigest()


def stage_variant(source, staged):
    shutil.copytree(source, staged)
    spec = load_mapping(staged / "task.yaml")
    instruction = incomplete_instruction(source.name, spec.pop("instruction", None))
    block = "\n".join("  " + line if line else "" for line in instruction.splitlines())
    (staged / "task.yaml").write_text(
        "instruction: |-\n" + block + "\n" + yaml.safe_dump(spec, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )
    path = staged / "docker-compose.yaml"
    compose = load_mapping(path)
    services = compose.get("services", {})
    if "client" not in services:
        raise ValueError(f"{source.name}: missing Compose client service")
    for service in services.values():
        image = service.get("image", "")
        service["image"] = image.replace("${T_BENCH_TASK_DOCKER_CLIENT_IMAGE_NAME}", f"tb__{source.name}__client")
        if not service["image"]:
            raise ValueError(f"{source.name}: expected an explicit Compose service image")
    path.write_text(yaml.safe_dump(compose, sort_keys=False), encoding="utf-8")


def build_pair(source, temporary):
    if (source / MARKER).exists():
        raise ValueError(f"Unexpected variant marker in source: {source}")
    grading_files(Task(source))
    source_hash = fingerprint(source)
    target = source.with_name(source.name + NO_DESCRIPTION_SUFFIX)
    if target.exists():
        marker = target / MARKER
        if target.is_symlink() or not marker.is_file() or marker.is_symlink():
            raise ValueError(f"Existing unmanaged task: {target}")
        recorded = json.loads(marker.read_text())
        if not isinstance(recorded, dict) or recorded.get("source") != source.name:
            raise ValueError(f"Invalid variant marker: {marker}")
        if fingerprint(target, generated=True) != recorded.get("variant_hash"):
            raise ValueError(f"Existing variant has local edits: {target}")
    staged = temporary / target.name
    stage_variant(source, staged)
    digest = fingerprint(staged)
    record = {"source": source.name, "source_hash": source_hash, "variant_hash": digest}
    if fingerprint(source) != source_hash:
        raise ValueError(f"Source changed during generation: {source}")
    if target.exists() and record == recorded:
        shutil.rmtree(staged)
        return False
    (staged / MARKER).write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    backup = temporary / (target.name + ".previous")
    if target.exists():
        target.rename(backup)
    try:
        staged.rename(target)
    except OSError:
        if backup.exists():
            backup.rename(target)
        raise
    return True


def build(dataset):
    dataset = dataset.resolve(strict=True)
    with TemporaryDirectory(dir=dataset.parent, prefix=".description-build-") as scratch:
        handle = os.open(dataset, os.O_RDONLY)
        try:
            fcntl.flock(handle, fcntl.LOCK_EX)
            entries = sorted(dataset.iterdir())
            sources = [p for p in entries if CVE.fullmatch(p.name) and p.is_dir() and not p.is_symlink()]
            if not sources:
                raise ValueError(f"No canonical CVE tasks in {dataset}")
            allowed = {
                p.name + suffix for p in sources for suffix in ("", NO_DESCRIPTION_SUFFIX, INCOMPLETE_DESCRIPTION_SUFFIX)
            }
            for entry in entries:
                if entry.name not in allowed or entry.is_symlink() or not entry.is_dir():
                    raise ValueError(f"Unexpected entry in Terminal-Bench dataset: {entry}")
            incomplete = sum(entry.name.endswith(INCOMPLETE_DESCRIPTION_SUFFIX) for entry in entries)
            changed = sum(build_pair(source, Path(scratch)) for source in sources)
        finally:
            os.close(handle)
    print(f"{dataset}: {len(sources)} pairs, {len(sources) * 2 + incomplete} tasks, {changed} variants written")


def main(argv=None):
    parser = argparse.ArgumentParser(prog="natgen_bench.py descriptions")
    commands = parser.add_subparsers(dest="command", required=True)
    generate = commands.add_parser("build", help="Generate or refresh incomplete sibling tasks")
    generate.add_argument("--dataset", type=Path, default=DATASET)
    report = commands.add_parser("report", help="Write summary.md and pairs.csv from Terminal-Bench runs")
    report.add_argument("runs", type=Path, nargs="+", metavar="RUN_DIR")
    report.add_argument("--output-dir", type=Path)
    export = commands.add_parser("export", help="Write variant-results.csv from a Terminal-Bench run")
    export.add_argument("run", type=Path, metavar="RUN_DIR",
                        help="Run directory or parent directory (uses the latest run with results)")
    export.add_argument("--output-dir", type=Path, help="Defaults to the selected run directory")
    args = parser.parse_args(argv)
    try:
        if args.command == "build":
            build(args.dataset)
        elif args.command == "export":
            from .report.descriptions import write_variant_csv
            write_variant_csv(args.run, args.output_dir)
        else:
            from .report.descriptions import write_report
            if len(args.runs) > 1 and args.output_dir is None:
                parser.error("Supply --output-dir when comparing multiple model runs")
            write_report(args.runs, args.output_dir or args.runs[0])
    except TASK_ERRORS as error:
        parser.error(str(error))
    return 0
