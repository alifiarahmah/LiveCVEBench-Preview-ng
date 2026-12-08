"""Derive one transformed image from a task's baseline image."""

from collections import Counter
from contextlib import contextmanager
from time import monotonic
import json
import os
import shutil
import uuid

from ..utils.docker import managed_container
from ..utils.fs import write_json_atomic
from ..utils.process import CommandFailed, ConfigurationNeeded, command
from ..transform import PARSER
from .overlay import build_overlay, rebuild_instruction
from .sources import OMITTED_REASONS, UNAVAILABLE_TARGET_REASONS, select_sources


@contextmanager
def measure(phases, name):
    start = monotonic()
    try:
        yield
    finally:
        phases[name] = phases.get(name, 0.0) + monotonic() - start


def process_task(plan, profile, directory, args, *, reserve_image=None, phases=None):
    if phases is None:
        phases = {}
    log = directory / "docker.log"
    if not PARSER.is_file():
        raise ConfigurationNeeded(f"Build or install the tree-sitter parser at {PARSER}")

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
        affected_files = profile.get("affected_files", [])
        coverage = [] if args.repository_source or affected_files else None
        try:
            with measure(phases, "extraction"), managed_container(docker, baseline) as container:
                selected = select_sources(
                    docker, container, workdir, directory, profile, coverage,
                )
            with measure(phases, "transformation"):
                records, context, rebuild_needed = build_overlay(
                    directory, selected, args.seed, args.transform, coverage,
                )
        finally:
            # Extracted source is staging data. Keep the diff and manifest.
            for path in directory.glob("root-*"):
                shutil.rmtree(path)
        report = {
            "baseline_image_id": image_info["Id"],
            "phase_seconds": phases,
            "source_roots": [str(tree.root) for tree in selected],
            "files_transformed": len(records),
            "files": records,
        }
        if affected_files:
            report["affected_files"] = affected_files
        if coverage is not None:
            for entry in coverage:
                if "attempts" not in entry:
                    entry["attempts"] = dict.fromkeys(args.transform, entry.get("reason", "not_attempted"))
            coverage.sort(key=lambda entry: entry["file"])
            write_json_atomic(directory / "coverage.json", coverage)
            counts = Counter(entry["status"] for entry in coverage)
            report["coverage_file"] = "coverage.json"
            report["coverage_counts"] = {
                status: counts[status] for status in ("changed", "unchanged", "skipped")
            }
        if affected_files:
            blocked = [
                entry for entry in coverage
                if entry["status"] != "changed" and entry.get("reason") not in OMITTED_REASONS
            ]
            if blocked:
                details = ", ".join(f"{entry['file']} ({entry['reason']})" for entry in blocked)
                unavailable = any(entry["reason"] in UNAVAILABLE_TARGET_REASONS for entry in blocked)
                status = "configuration-needed" if unavailable else "incomplete-coverage"
                return {**report, "status": status, "reason": f"Incomplete affected-file coverage: {details}"}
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
            with measure(phases, "image_build"):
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
            with measure(phases, "validation"):
                results = []
                for tag in (baseline, image):
                    entrypoint, *argv = profile["smoke"]
                    with managed_container(docker, tag, entrypoint, argv) as container:
                        results.append(docker(
                            "start", "--attach", container, timeout=args.smoke_timeout,
                        ))
                        exit_code = docker("inspect", "--format", "{{.State.ExitCode}}", container).strip()
                        if exit_code != b"0":
                            return {**report, "status": "validation-failed",
                                    "reason": f"Functional check exited {exit_code.decode()}"}
        except CommandFailed as error:
            return {**report, "status": "validation-failed", "reason": str(error)}
        if results[0] != results[1]:
            return {**report, "status": "validation-failed", "reason": "Functional check stdout differs"}
        return {**report, "status": "validated"}
    finally:
        if reserve_image is None:
            docker("image", "rm", baseline)
