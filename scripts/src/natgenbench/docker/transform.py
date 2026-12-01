"""Derive a NatGen image for a prepared task and record the outcome."""

import argparse
import tarfile

from ..utils.process import CommandFailed, ConfigurationNeeded
from ..config import COMPARISONS
from ..transform import TRANSFORM_NAMES
from . import cache
from .fixture import validate_fixture_images
from .process import measure, process_task
from .profiles import AFFECTED_FILES_REQUIRED, CVE_TASK_ID, profile_for


def build_variant(task, profile, directory, reserve_image, fixture, phases):
    args = argparse.Namespace(
        seed=0, transform=TRANSFORM_NAMES, repository_source=True,
        transform_only=False, build_timeout=1800, smoke_timeout=60,
    )
    profile = profile.copy()
    fixture_smoke = profile.pop("smoke", None) if fixture else None
    report = process_task(
        {"image": task.baseline_image}, profile, directory, args, reserve_image=reserve_image, phases=phases,
    )
    if report.get("baseline_image_id", task.baseline_id) != task.baseline_id:
        report.update(status="failed", reason="NatGen used a different baseline image")
    if report["status"] in COMPARISONS and report.get("image_id") == task.baseline_id:
        report.update(status="unchanged", reason="The derived image has the same ID as the baseline")
    if report["status"] == "unchanged":
        report.setdefault("reason", "No applicable transformation produced a source change")
    if report["status"] == "built-unverified":
        if fixture_smoke is None:
            report["reason"] = "No smoke check configured"
        else:
            report["smoke_runner"] = "host-venv"
            with measure(phases, "validation"):
                report.update(validate_fixture_images(task, report["image"], fixture_smoke, directory / "docker.log"))
    return report


def transform_task(task, profiles, directory, reserve_image, *, fixture=False, cache_root=cache.CACHE_ROOT):
    phases = {}
    cache_status = "bypassed"
    key = None
    identity = None
    scope = {"scope": "repository"}
    cve_task = CVE_TASK_ID.fullmatch(task.name) is not None
    if cve_task:
        scope = {"scope": "affected-files", "affected_files": []}
    try:
        profile = profile_for(profiles, task.name, repository_source=True, discover_roots=True)
        if cve_task and "affected_files" not in profile:
            raise ConfigurationNeeded(AFFECTED_FILES_REQUIRED)
        if "affected_files" in profile:
            scope = {"scope": "affected-files", "affected_files": profile["affected_files"]}
        log = directory / "docker.log"
        identity = cache.baseline_identity(task, log)
        if cache_root is None or "smoke" not in profile:
            report = build_variant(task, profile, directory, reserve_image, fixture, phases)
        else:
            key = cache.digest([cache.recipe(task, profile, fixture), identity])
            with cache.entry_lock(cache_root, key) as entry:
                report = cache.restore(entry, directory, reserve_image, log)
                if report is None:
                    cache_status = "miss"
                    report = build_variant(task, profile, directory, reserve_image, fixture, phases)
                    cache.publish(entry, directory, report, log)
                else:
                    cache_status = "hit"
                    report["baseline_image_id"] = task.baseline_id
                    phases.update(dict.fromkeys(("extraction", "transformation", "image_build", "validation"), 0.0))
    except ConfigurationNeeded as error:
        report = {"status": "configuration-needed", "reason": str(error)}
    except (CommandFailed, OSError, ValueError, ImportError, tarfile.TarError) as error:
        report = {"status": "failed", "reason": str(error)}
    return {
        "task": task.name, "seed": 0, "transformations": TRANSFORM_NAMES, "baseline_image": task.baseline_image,
        **scope, **report, "phase_seconds": phases, "variant_cache": cache_status, "variant_key": key,
        "baseline_platform_image": identity,
    }
