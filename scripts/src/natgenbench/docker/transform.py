"""Derive a NatGen image for a prepared task and record the outcome."""

import argparse
import tarfile

from ..utils.docker import image_id
from ..utils.process import CommandFailed, ConfigurationNeeded
from ..config import COMPARISONS
from ..transform import TRANSFORM_NAMES
from .fixture import validate_fixture_images
from .process import process_task
from .profiles import profile_for


def transform_task(task, profiles, directory, reserve_image, *, fixture=False):
    args = argparse.Namespace(
        seed=0, transform=TRANSFORM_NAMES, repository_source=True,
        transform_only=False, build_timeout=1800, smoke_timeout=60,
    )
    try:
        profile = profile_for(profiles, task.name, repository_source=True, discover_roots=True)
        log = directory / "docker.log"
        if image_id(task.baseline_image, log) != task.baseline_id:
            raise ConfigurationNeeded("The baseline image changed after the first evaluation")
        fixture_smoke = profile.pop("smoke", None) if fixture else None
        report = process_task(
            {"image": task.baseline_image}, profile, directory, args, reserve_image=reserve_image,
        )
        if report.get("baseline_image_id", task.baseline_id) != task.baseline_id:
            report.update(status="failed", reason="NatGen used a different baseline image")
        if report["status"] in COMPARISONS and report.get("image_id") == task.baseline_id:
            report.update(status="unchanged", reason="The derived image has the same ID as the baseline")
        if report["status"] == "unchanged":
            report.setdefault("reason", "No applicable transformation produced a source change")
        if report["status"] == "built-unverified":
            report["reason"] = "No smoke check configured"
        if fixture_smoke is not None and report["status"] == "built-unverified":
            report["smoke_runner"] = "host-venv"
            report.pop("reason")
            report.update(validate_fixture_images(task, report["image"], fixture_smoke, log))
    except ConfigurationNeeded as error:
        report = {"status": "configuration-needed", "reason": str(error)}
    except (CommandFailed, OSError, ValueError, ImportError, tarfile.TarError) as error:
        report = {"status": "failed", "reason": str(error)}
    return {
        "task": task.name, "seed": args.seed, "transformations": args.transform,
        "baseline_image": task.baseline_image, **report,
    }
