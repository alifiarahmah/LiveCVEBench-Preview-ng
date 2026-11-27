"""Compare OpenCode repair results on original and NatGen-transformed images."""

import argparse
import ast
from contextlib import contextmanager
import csv
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
from time import sleep
from uuid import uuid4

import yaml

import natgen_docker as natgen
import natgen_bench_time as timing
from natgen_bench_tasks import (
    NEEDS_REVIEW, VERIFIED_SUITE, select_tasks, stage_task, stage_transformed, verify_task_inputs,
)


ROOT = Path(__file__).resolve().parent.parent
FIXTURE = ROOT / "examples/natgen-bench"
TB_VERSION = "0.2.18"
OPENCODE_VERSION = "2.2.5"
MODELS = {
    "gpt-6.1-sol": "openrouter/openai/gpt-6.1-sol",
    "deepseek-v4.1-flash": "openrouter/deepseek/deepseek-v4.1-flash",
}
RUNTIME_FIELDS = {
    "command", "entrypoint", "environment", "env_file", "user", "working_dir", "healthcheck", "init",
    "depends_on", "networks", "expose", "ports", "restart", "hostname", "domainname", "links",
    "platform", "pull_policy", "read_only", "stop_grace_period", "stop_signal", "tmpfs", "volumes",
    "container_name", "tty", "stdin_open", "shm_size", "devices", "cap_add",
}
FUNCTIONAL_GRADING_NOTE = (
    "For tasks in the checks catalog, grades measure normal application behavior. "
    "Patch effectiveness is outside their grading scope."
)
LOG_MOUNTS = [
    "${T_BENCH_TASK_LOGS_PATH}:${T_BENCH_CONTAINER_LOGS_PATH}",
    "${T_BENCH_TASK_AGENT_LOGS_PATH}:${T_BENCH_CONTAINER_AGENT_LOGS_PATH}",
]
COMPLETED = {"passed", "failed"}
COMPARISONS = {"validated": "validated", "built-unverified": "unverified"}
TASK_ERRORS = (natgen.ConfigurationNeeded, natgen.CommandFailed, OSError, ValueError, yaml.YAMLError)


@dataclass
class BenchRun:
    results: dict[str, str] = field(default_factory=dict)
    path: Path | None = None
    error: str = ""


def run_id():
    return datetime.now(timezone.utc).strftime("%Y%m%dt%H%M%Sz") + "-" + uuid4().hex[:8]


def compose_file(task, value, files, *, directory=False):
    path = natgen.local_path(task.path, value)
    relative = Path(value)
    if relative.is_absolute() or relative == Path(".") or ".." in relative.parts or task.path / relative != path:
        raise natgen.ConfigurationNeeded(f"Compose input must be a relative regular path inside the task: {value}")
    if path.is_file():
        files.add(relative)
    elif directory and path.is_dir():
        for entry in path.rglob("*"):
            if entry.is_symlink() or not (entry.is_file() or entry.is_dir()):
                raise natgen.ConfigurationNeeded(f"Invalid file in Compose mount: {entry.relative_to(task.path)}")
        files.add(relative)
    else:
        raise natgen.ConfigurationNeeded(f"Compose input is missing or has the wrong file type: {value}")


def compose_mount(task, mount, volumes, files):
    if mount in LOG_MOUNTS:
        return
    if isinstance(mount, str):
        fields = mount.split(":")
        if len(fields) == 1 and fields[0].startswith("/"):
            return  # Anonymous volume, allocated by Docker for each container.
        if len(fields) in (2, 3) and fields[0] in volumes:
            return
        if len(fields) == 3 and fields[0].startswith("./") and fields[2] == "ro":
            compose_file(task, fields[0], files, directory=True)
            return
    elif isinstance(mount, dict):
        kind = mount.get("type")
        source = mount.get("source")
        if kind == "tmpfs" or (kind == "volume" and (source is None or isinstance(source, str) and source in volumes)):
            return
        if kind == "bind" and mount.get("read_only") is True:
            options = mount.get("bind", {})
            if isinstance(options, dict) and options.keys() <= {"create_host_path"}:
                compose_file(task, source, files, directory=True)
                return
    raise natgen.ConfigurationNeeded("Use project-local volumes or read-only mounts from the task directory")


def compose_config(task):
    compose = next((task.path / name for name in natgen.COMPOSE_FILES if (task.path / name).is_file()), None)
    if compose is None:
        return {"services": {"client": {"command": ["sleep", "infinity"]}}}, set()

    config = natgen.load_mapping(compose)
    services = config.get("services")
    if not isinstance(services, dict) or "client" not in services:
        raise natgen.ConfigurationNeeded("Compose requires a Terminal-Bench client service")
    if any(key not in {"version", "name", "services", "volumes", "networks"} and not str(key).startswith("x-")
           for key in config):
        raise natgen.ConfigurationNeeded("Unsupported top-level Compose settings")

    staged = {"services": {}}
    files = set()
    if (task.path / ".env").exists():
        compose_file(task, ".env", files)
    for resource, driver in (("volumes", "local"), ("networks", "bridge")):
        if resource not in config:
            continue
        entries = config[resource]
        if not isinstance(entries, dict):
            raise natgen.ConfigurationNeeded(f"Compose {resource} must be a mapping")
        staged[resource] = {}
        for name, options in entries.items():
            if options is None:
                options = {}
            allowed = {"name", "external", "driver", "labels"}
            if resource == "networks":
                allowed |= {"internal", "attachable", "enable_ipv6", "ipam"}
            if (not isinstance(options, dict) or options.keys() - allowed or options.get("external")
                    or options.get("driver", driver) != driver):
                raise natgen.ConfigurationNeeded(f"Compose {resource} must be managed by the trial project: {name}")
            # Let Compose scope resource names to the Terminal-Bench trial.
            staged[resource][name] = {key: value for key, value in options.items() if key != "name"}

    for name, settings in services.items():
        if not isinstance(settings, dict) or settings.keys() - (RUNTIME_FIELDS | {"build", "image"}):
            raise natgen.ConfigurationNeeded(f"Service {name!r} contains unsupported Compose settings")
        runtime = {key: value for key, value in settings.items() if key in RUNTIME_FIELDS}
        mounts = runtime.get("volumes", [])
        if not isinstance(mounts, list):
            raise natgen.ConfigurationNeeded(f"Service {name!r} volumes must be a list")
        for mount in mounts:
            compose_mount(task, mount, staged.get("volumes", {}), files)
        if "env_file" in runtime:
            env_files = runtime["env_file"]
            for entry in env_files if isinstance(env_files, list) else [env_files]:
                compose_file(task, entry.get("path") if isinstance(entry, dict) else entry, files)
        staged["services"][name] = runtime
    return staged, files


def prepare_task(task, profiles, run, reserve_image):
    verify_task_inputs(task)
    compose, files = compose_config(task)
    raw = profiles.get(task.name)
    image_fields = {key: raw[key] for key in ("image", "service") if key in raw} if isinstance(raw, dict) else {}
    if image_fields.get("service", "client") != "client":
        raise natgen.ConfigurationNeeded("Select the client service")
    profile = natgen.profile_for({task.name: image_fields}, task.name)
    log = run / "preparation" / f"{task.name}.log"
    for index, (name, runtime) in enumerate(compose["services"].items()):
        client = name == "client"
        plan = natgen.describe_task(task.path, {**(profile if client else {}), "service": name})
        service_tag = reserve_image("baseline" if client else f"service-{index}")
        service_id = pin_image(
            plan, service_tag, log, platform=runtime.get("platform"),
            pull_policy="never" if client and "image" in profile else runtime.get("pull_policy", "missing"),
        )
        runtime.update(image=service_tag, pull_policy="never")
        if client:
            task.baseline_image = service_tag
            task.baseline_id = service_id

    client = compose["services"]["client"]
    client.setdefault("environment", ["TEST_DIR=${T_BENCH_TEST_DIR}"])
    client["container_name"] = "${T_BENCH_TASK_DOCKER_CLIENT_CONTAINER_NAME}"
    mounts = client.setdefault("volumes", [])
    mounts.extend(mount for mount in LOG_MOUNTS if mount not in mounts)
    return compose, files


def pin_image(plan, tag, log, *, platform, pull_policy):
    platform_flags = ["--platform", platform] if platform else []
    if "image" in plan:
        image = plan["image"]
        if pull_policy == "always":
            natgen.command(["docker", "pull", *platform_flags, image], log, 1800)
        try:
            identifier = image_id(image, log)
        except natgen.CommandFailed:
            if pull_policy in {"always", "never"}:
                raise
            natgen.command(["docker", "pull", *platform_flags, image], log, 1800)
            identifier = image_id(image, log)
        natgen.command(["docker", "image", "tag", identifier, tag], log, 30)
        return identifier

    flags = [flag for key in plan["args"] for flag in ("--build-arg", key)]
    args = ["build", *platform_flags, "--tag", tag, "--file", plan["dockerfile"], *flags, plan["context"]]
    if "OPENROUTER_API_KEY" in plan["args"]:
        raise natgen.ConfigurationNeeded("Keep the OpenRouter key out of image build arguments")
    env = {**os.environ, **plan["args"]}
    natgen.command(["docker", *args], log, 1800, env=env)
    return image_id(tag, log)


def image_id(tag, log):
    return natgen.command(["docker", "image", "inspect", "--format", "{{.Id}}", tag], log, 30).decode().strip()


def check_fixture_source(path):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 4096:
        raise ValueError("Expected a small regular inventory.py in the fixture image")
    tree = ast.parse(path.read_bytes())
    # Only the bundled fixture's comparison may run on the host.
    match tree.body:
        case [ast.FunctionDef(
            name="has_room", decorator_list=[], returns=None,
            args=ast.arguments(posonlyargs=[], args=[ast.arg(arg=first, annotation=None),
                                                   ast.arg(arg=second, annotation=None)],
                               vararg=None, kwonlyargs=[], kwarg=None, defaults=[]),
            body=[ast.Return(value=ast.Compare(
                left=ast.Name(id=left), ops=[op], comparators=[ast.Name(id=right)],
            ))],
        ) as function]:
            if (
                not getattr(function, "type_params", ())
                and {left, right} == {first, second}
                and isinstance(op, (ast.Lt, ast.LtE, ast.Gt, ast.GtE))
            ):
                return
    raise ValueError("Expected inventory.py to contain only the fixture comparison")


def validate_fixture_images(task, transformed_image, smoke, log):
    """Check the bundled Python fixture without starting either container."""
    if len(smoke) != 3 or smoke[1] != "-c":
        raise natgen.ConfigurationNeeded("The inventory fixture requires a Python -c smoke check")

    def docker(*words, timeout=60):
        return natgen.command(["docker", *words], log, timeout)

    outputs = []
    for stage, image in (("baseline", task.baseline_image), ("transformed", transformed_image)):
        try:
            with TemporaryDirectory(prefix="natgen-inventory-") as staging:
                source = Path(staging) / "inventory.py"
                with natgen.managed_container(docker, image) as container:
                    docker("cp", f"{container}:/app/inventory.py", str(source))
                check_fixture_source(source)
                # The fixture is a standalone module. Ignore the caller's
                # Python search paths and load only the copied module.
                script = "import sys; sys.path.insert(0, sys.argv.pop(1)); " + smoke[2]
                outputs.append(natgen.command(
                    [sys.executable, "-I", "-S", "-B", "-c", script, staging], log, 60,
                ))
        except (natgen.CommandFailed, OSError, SyntaxError, ValueError) as error:
            return {"status": "validation-failed", "reason": f"{stage} fixture smoke: {error}"}
    if outputs[0] != outputs[1]:
        return {"status": "validation-failed", "reason": "Fixture smoke stdout differs between images"}
    return {"status": "validated"}


def transform_task(task, profiles, directory, reserve_image, *, fixture=False):
    args = argparse.Namespace(
        seed=0, transform=natgen.adapter.TRANSFORM_NAMES, repository_source=True,
        transform_only=False, build_timeout=1800, smoke_timeout=60,
    )
    try:
        profile = natgen.profile_for(profiles, task.name, repository_source=True, discover_roots=True)
        log = directory / "docker.log"
        if image_id(task.baseline_image, log) != task.baseline_id:
            raise natgen.ConfigurationNeeded("The baseline image changed after the first evaluation")
        fixture_smoke = profile.pop("smoke", None) if fixture else None
        report = natgen.process_task(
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
    except natgen.ConfigurationNeeded as error:
        report = {"status": "configuration-needed", "reason": str(error)}
    except (natgen.CommandFailed, OSError, ValueError, ImportError, tarfile.TarError) as error:
        report = {"status": "failed", "reason": str(error)}
    return {
        "task": task.name, "seed": args.seed, "transformations": args.transform,
        "baseline_image": task.baseline_image, **report,
    }


def read_results(path, task_names):
    raw = json.loads(path.read_text())
    if not isinstance(raw, dict) or not isinstance(raw.get("results"), list):
        raise ValueError("Invalid Terminal-Bench results.json")
    results = {}
    for trial in raw["results"]:
        if not isinstance(trial, dict):
            raise ValueError("Invalid trial in results.json")
        task_id = trial.get("task_id")
        if not isinstance(task_id, str) or task_id not in task_names or task_id in results:
            raise ValueError("Unexpected or duplicate task in results.json")
        completed = (
            isinstance(trial.get("is_resolved"), bool)
            and trial.get("failure_mode") in (None, "none", "unset")
            and bool(trial.get("parser_results"))
        )
        if completed:
            results[task_id] = "passed" if trial["is_resolved"] else "failed"
        else:
            results[task_id] = "error"
    return {name: results.get(name, "missing_result") for name in sorted(task_names)}


def benchmark(tb, stage, model, dataset, run, api_key, label=None):
    tasks = {path.name for path in dataset.iterdir()}
    if not tasks:
        print(f"{stage} {model}: no eligible tasks", flush=True)
        return BenchRun()

    output_dir = run / "terminal-bench"
    run_name = f"{run.name}-{stage}-{model}" + (f"-{label}" if label else "")
    raw = output_dir / run_name / "results.json"
    console_log = output_dir / f"{run_name}.log"
    print(f"{stage} {model}: evaluating {len(tasks)} task(s). Log: {console_log}", flush=True)
    command = [
        str(tb), "run", "--dataset-path", str(dataset),
        "--agent", "opencode",
        "--model", MODELS[model], "--agent-kwarg", f"version={OPENCODE_VERSION}",
        "--n-concurrent", "1", "--n-attempts", "1", "--output-path", str(output_dir),
        # The driver owns image cleanup. Terminal-Bench still stops the trial containers.
        "--run-id", run_name, "--no-upload-results", "--no-rebuild", "--no-cleanup",
    ]
    try:
        with console_log.open("w", encoding="utf-8") as log:
            process = subprocess.run(
                command, stdout=log, stderr=subprocess.STDOUT, check=False,
                env={**os.environ, "OPENROUTER_API_KEY": api_key},
            )
        error = f"Terminal-Bench exited {process.returncode}" if process.returncode else ""
        if raw.is_file():
            results = read_results(raw, tasks)
        else:
            error = f"{error or 'Terminal-Bench finished'} without writing results.json"
            results = dict.fromkeys(sorted(tasks), "missing_result")
    except (OSError, ValueError) as exc:
        error = str(exc)
        results = dict.fromkeys(sorted(tasks), "missing_result")

    passed = sum(status == "passed" for status in results.values())
    completed = sum(status in COMPLETED for status in results.values())
    print(f"{stage} {model}: {passed}/{completed} resolved, {len(tasks) - completed} missing or errored", flush=True)
    print(f"  Results: {raw}" if raw.is_file() else f"  Results unavailable. See: {console_log}", flush=True)
    if error:
        print(f"  Run issue: {error}", flush=True)
    return BenchRun(results, raw if raw.is_file() else None, error)


def ratio(passed, total):
    return f"{passed}/{total} ({passed / total:.1%})" if total else "n/a"


def relative_link(path, run):
    try:
        return str(path.relative_to(run))
    except ValueError:
        return str(path)


def selection_summary(tasks):
    awaiting_review = sum(bool(task.review_error) for task in tasks)
    return f"Selected: {len(tasks)}. Runnable: {len(tasks) - awaiting_review}. Needs review: {awaiting_review}."


def report_intro(tasks):
    lines = [selection_summary(tasks), ""]
    if any(task.review is not None for task in tasks):
        lines.extend([FUNCTIONAL_GRADING_NOTE, ""])
    return lines


def preparation_status(task):
    if task.review_error:
        return NEEDS_REVIEW
    if task.prepare_error:
        return "preparation-failed"
    return task.transform.get("status", "not_run")


def write_natgen_only_report(run, tasks, transformed, models=MODELS):
    rows = []
    lines = [
        "# NatGen only",
        "",
        *report_intro(tasks),
        "| Model | NatGen resolved |",
        "| --- | ---: |",
    ]
    for model in models:
        results = transformed[model].results
        resolved = sum(status == "passed" for status in results.values())
        total = sum(status in COMPLETED for status in results.values())
        lines.append(f"| {model} | {ratio(resolved, total)} |")
    lines.extend([
        "", "## Task results", "",
        "| Task | Model | NatGen | Reason |",
        "| --- | --- | --- | --- |",
    ])
    for task in tasks:
        for model in models:
            result = NEEDS_REVIEW if task.review_error else transformed[model].results.get(task.name, "not_run")
            reasons = []
            if task.review_error:
                reasons.append(task.review_error)
            elif task.prepare_error:
                reasons.append(task.prepare_error)
            elif task.transform.get("reason"):
                reasons.append(task.transform["reason"])
            if result not in COMPLETED | {NEEDS_REVIEW} and (result != "not_run" or not reasons):
                reasons.append(f"NatGen {transformed[model].error or result.replace('_', ' ')}")
            reason = " ".join(" / ".join(reasons).split()).replace("|", r"\|")
            rows.append({
                "task": task.name, "model": MODELS[model], "natgen": result,
                "natgen_status": preparation_status(task),
                "natgen_image_id": task.transform.get("image_id", ""),
                "reason": reason, "natgen_results": transformed[model].path or "",
            })
            lines.append(f"| {task.name} | {model.rsplit('/', 1)[-1]} | {result} | {reason} |")
    lines.extend(["", "## Artifacts", "", "- [Per-task results](results.csv)", "- [Per-task timings](time.csv)"])
    for model, result in transformed.items():
        if result.path:
            lines.append(f"- [natgen {model} raw results]({relative_link(result.path, run)})")
        if result.error:
            lines.append(f"- natgen {model} had an execution or results error. See its console log.")
    for task in tasks:
        if task.baseline_image:
            lines.append(f"- [{task.name} NatGen manifest](natgen/{task.name}/manifest.json)")
    with (run / "results.csv").open("w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    summary = "\n".join(lines) + "\n"
    (run / "summary.md").write_text(summary, encoding="utf-8")
    print(f"\n{summary}\nSummary: {run / 'summary.md'}\nCSV: {run / 'results.csv'}", flush=True)


def write_reports(run, tasks, baseline, transformed, models=MODELS, natgen_only=False):
    if natgen_only:
        return write_natgen_only_report(run, tasks, transformed, models)
    rows = []
    lines = [
        "# Baseline vs. NatGen",
        "",
        *report_intro(tasks),
        "Baseline resolved includes all graded baseline tasks. Each paired rate uses tasks graded in both stages for the same model.",
        "",
        "| Model | Baseline resolved | Validated pairs | Validated baseline | Validated NatGen | Unverified pairs | Unverified baseline | Unverified NatGen | Skipped pairs |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for model in models:
        before = baseline[model].results
        after = transformed[model].results
        groups = {name: [] for name in ("validated", "unverified", "skipped")}
        for task in tasks:
            original = before.get(task.name, "not_run")
            derived = after.get(task.name, "not_run")
            status = preparation_status(task)
            comparison = COMPARISONS.get(status, "skipped")
            if original not in COMPLETED or derived not in COMPLETED:
                comparison = "skipped"
            reasons = []
            if task.review_error:
                status = comparison = NEEDS_REVIEW
                reasons.append(task.review_error)
            elif task.prepare_error:
                reasons.append(task.prepare_error)
            elif task.transform.get("reason"):
                reasons.append(task.transform["reason"])
            for stage, result, grade in (("Baseline", baseline[model], original), ("NatGen", transformed[model], derived)):
                if grade not in COMPLETED and (grade != "not_run" or not reasons):
                    reasons.append(f"{stage} {result.error or grade.replace('_', ' ')}")
            row = {
                "task": task.name, "model": MODELS[model], "baseline": original, "natgen": derived,
                "matched": comparison in {"validated", "unverified"}, "comparison": comparison,
                "baseline_image_id": task.baseline_id, "natgen_image_id": task.transform.get("image_id", ""),
                "natgen_status": status, "reason": " / ".join(reasons),
                "baseline_results": baseline[model].path or "",
                "natgen_results": transformed[model].path or "",
            }
            groups["skipped" if comparison == NEEDS_REVIEW else comparison].append(row)
            rows.append(row)
        resolved = sum(status == "passed" for status in before.values())
        total = sum(status in COMPLETED for status in before.values())
        totals = [model, ratio(resolved, total)]
        for group in ("validated", "unverified"):
            paired = groups[group]
            count = len(paired)
            totals.extend([
                str(count), ratio(sum(row["baseline"] == "passed" for row in paired), count),
                ratio(sum(row["natgen"] == "passed" for row in paired), count),
            ])
        totals.append(str(len(groups["skipped"])))
        lines.append("| " + " | ".join(totals) + " |")
    lines.extend([
        "", "## Task results", "",
        "| Task | Model | Baseline | NatGen | Comparison | Reason |",
        "| --- | --- | --- | --- | --- | --- |",
    ])
    for row in rows:
        model = row["model"].rsplit("/", 1)[-1]
        reason = " ".join(row["reason"].split()).replace("|", r"\|")
        lines.append(f"| {row['task']} | {model} | {row['baseline']} | {row['natgen']} | {row['comparison']} | {reason} |")
    lines.extend(["", "## Artifacts", "", "- [Per-task results](results.csv)", "- [Per-task timings](time.csv)"])
    for stage, runs in (("baseline", baseline), ("natgen", transformed)):
        for model, result in runs.items():
            if result.path:
                lines.append(f"- [{stage} {model} raw results]({relative_link(result.path, run)})")
            if result.error:
                lines.append(f"- {stage} {model} had an execution or results error. See its console log.")
    for task in tasks:
        if task.baseline_image:
            lines.append(f"- [{task.name} NatGen manifest](natgen/{task.name}/manifest.json)")
    with (run / "results.csv").open("w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    summary = "\n".join(lines) + "\n"
    (run / "summary.md").write_text(summary, encoding="utf-8")
    print(f"\n{summary}\nSummary: {run / 'summary.md'}\nCSV: {run / 'results.csv'}", flush=True)


DOCKER_DOWN_MARKERS = ("failed to connect to the docker API", "Error creating docker client")


def docker_down(message):
    return bool(message) and any(marker in message for marker in DOCKER_DOWN_MARKERS)


def docker_health(log):
    try:
        natgen.command(["docker", "info", "--format", "{{.ServerVersion}}"], log, 30)
    except natgen.CommandFailed as error:
        raise natgen.ConfigurationNeeded(f"Docker is unavailable: {error}") from error


def write_task_state(path, data):
    temporary = path.with_suffix(".tmp")
    natgen.write_json(temporary, data)
    temporary.replace(path)


def remove_task_images(journal, log):
    try:
        tags = json.loads(journal.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return
    except (OSError, ValueError) as error:
        raise natgen.ConfigurationNeeded(f"Cannot read pending image tags in {journal}: {error}") from error

    pattern = (
        rf"natgen-bench:{re.escape(journal.parent.name)}-[0-9a-f]{{32}}-"
        r"(?:baseline|service-[0-9]+|natgen-base|transformed)"
    )
    if not isinstance(tags, list) or any(not isinstance(tag, str) or not re.fullmatch(pattern, tag) for tag in tags):
        raise natgen.ConfigurationNeeded(f"Invalid pending image tags in {journal}")

    failures = []
    for tag in reversed(tags):
        for attempt in range(2):
            try:
                natgen.command(["docker", "image", "rm", "--no-prune", tag], log, 30)
            except (natgen.CommandFailed, OSError) as error:
                if isinstance(error, natgen.CommandFailed) and "no such image" in error.detail.lower():
                    break
                detail = str(error)
            else:
                break
            if attempt == 0:
                sleep(1)
        else:
            failures.append(f"{tag} ({detail})")

    if failures:
        raise natgen.ConfigurationNeeded(
            f"Could not remove task images: {', '.join(failures)}. Pending tags: {journal}. Docker log: {log}"
        )
    try:
        journal.unlink(missing_ok=True)
    except OSError as error:
        raise natgen.ConfigurationNeeded(f"Cannot clear pending image tags in {journal}: {error}") from error


@contextmanager
def task_image_scope(state, log):
    """Record task image tags before creation so cleanup can resume after an interruption."""
    journal = state / "pending-images.json"
    remove_task_images(journal, log)
    prefix = f"natgen-bench:{state.name}-{uuid4().hex}"
    tags = []

    def reserve_image(role):
        tag = f"{prefix}-{role}"
        tags.append(tag)
        write_task_state(journal, tags)
        return tag

    task_failed = False
    try:
        yield reserve_image
    except BaseException:
        task_failed = True
        raise
    finally:
        try:
            remove_task_images(journal, log)
        except natgen.ConfigurationNeeded as error:
            if not task_failed:
                raise
            print(f"Image cleanup failed: {error}", file=sys.stderr, flush=True)


def load_baseline_results(run_dir, models, task_names):
    run_dir = Path(run_dir).resolve()
    results = {}
    for model in models:
        path = run_dir / "terminal-bench" / f"{run_dir.name}-baseline-{model}" / "results.json"
        if not path.is_file():
            raise natgen.ConfigurationNeeded(f"Baseline results not found: {path}")
        raw = json.loads(path.read_text())
        if not isinstance(raw, dict) or not isinstance(raw.get("results"), list):
            raise natgen.ConfigurationNeeded(f"Invalid Terminal-Bench results: {path}")
        available = {trial.get("task_id") for trial in raw["results"] if isinstance(trial, dict)}
        loaded = read_results(path, available)
        results[model] = BenchRun(
            {name: loaded.get(name, "missing_result") for name in task_names}, path, "",
        )
    return results


def load_done(path):
    try:
        saved = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return saved if isinstance(saved, dict) else None


def checkpoint_for(task, run):
    saved = load_done(run / "tasks" / task.name / "done.json")
    if saved is not None and (
        saved.get("task_path") != str(task.path)
        or saved.get("grading_fingerprint") != task.grading_fingerprint
    ):
        raise natgen.ConfigurationNeeded(
            f"{task.name}: checkpoint cannot be verified against this task and its grading inputs. "
            "Choose a fresh --run-dir."
        )
    return saved


def evaluate_stage(tb, stage, task, dataset, run, api_key, runs):
    grades = {}
    for model, aggregate in runs.items():
        docker_health(run / "docker.log")
        result = benchmark(tb, stage, model, dataset, run, api_key, label=task.name)
        if docker_down(result.error):
            raise natgen.ConfigurationNeeded(f"Docker became unavailable: {result.error}")
        grades[model] = result.results.get(task.name, "missing_result")
        aggregate.results[task.name] = grades[model]
        aggregate.error = aggregate.error or result.error
    return grades


def run_task(tb, task, profiles, run, api_key, baseline, transformed, saved, *, fixture, do_baseline):
    state = run / "tasks" / task.name
    state.mkdir(parents=True, exist_ok=True)
    baseline_ds = state / "baseline"
    natgen_ds = state / "natgen"
    done_file = state / "done.json"

    # Keep each task's images through its last trial, then remove its tags.
    with task_image_scope(state, run / "docker.log") as reserve_image:
        if saved is not None:
            task.baseline_image = saved.get("baseline_image", "")
            task.baseline_id = saved.get("baseline_id", "")
            task.transform = saved.get("transform", {})
            for stage, runs in (("baseline", baseline), ("natgen", transformed)):
                for model, aggregate in runs.items():
                    grade = saved.get(stage, {}).get(model)
                    if grade is not None:
                        aggregate.results[task.name] = grade
            print(f"{task.name}: resumed from {done_file}", flush=True)
            return

        try:
            compose, files = prepare_task(task, profiles, run, reserve_image)
            if baseline_ds.exists():
                shutil.rmtree(baseline_ds)
            stage_task(task, baseline_ds, compose, files)
        except TASK_ERRORS as error:
            task.prepare_error = str(error)
            task.baseline_image = ""
            print(f"{task.name}: baseline unavailable. {error}", flush=True)
            return

        record = {
            "task": task.name, "task_path": str(task.path), "grading_fingerprint": task.grading_fingerprint,
            "baseline_image": task.baseline_image, "baseline_id": task.baseline_id, "baseline": {}, "natgen": {},
        }
        if task.review is not None:
            record["grading"] = "functional-only"
        if do_baseline:
            record["baseline"] = evaluate_stage(tb, "baseline", task, baseline_ds, run, api_key, baseline)

        preparation_started = datetime.now(timezone.utc).isoformat()
        directory = run / "natgen" / task.name
        if directory.exists():
            shutil.rmtree(directory)
        directory.mkdir(parents=True)
        manifest = directory / "manifest.json"
        task.transform = transform_task(task, profiles, directory, reserve_image, fixture=fixture)
        preparation = {"started_at": preparation_started, "models": [MODELS[model] for model in transformed]}
        task.transform["preparation_timing"] = preparation
        transform_reason = task.transform.get("reason", "")
        if task.transform["status"] in COMPARISONS and not docker_down(transform_reason):
            natgen.write_json(manifest, task.transform)
            if natgen_ds.exists():
                shutil.rmtree(natgen_ds)
            try:
                stage_transformed(task, baseline_ds, natgen_ds)
            except TASK_ERRORS as error:
                task.transform.update(status="staging-failed", reason=str(error))

        preparation["ended_at"] = datetime.now(timezone.utc).isoformat()
        natgen.write_json(manifest, task.transform)
        print(f"{task.name}: {task.transform['status']}. Manifest: {manifest}", flush=True)
        if docker_down(transform_reason):
            raise natgen.ConfigurationNeeded(f"Docker became unavailable: {transform_reason}")
        if task.transform["status"] in COMPARISONS:
            record["natgen"] = evaluate_stage(tb, "natgen", task, natgen_ds, run, api_key, transformed)

        record["transform"] = task.transform
        write_task_state(done_file, record)


def execute(tb, tasks, profiles, run, api_key, *, fixture=False, models=MODELS,
            skip_baseline=False, reuse_baseline=None):
    runnable = [task for task in tasks if not task.review_error]
    checkpoints = {task.name: checkpoint_for(task, run) for task in runnable}
    baseline = {model: BenchRun() for model in models}
    transformed = {model: BenchRun() for model in models}
    do_baseline = reuse_baseline is None and not skip_baseline
    natgen_only = skip_baseline and reuse_baseline is None
    model_names = [MODELS[model] for model in models]
    timings = {}
    for task in tasks:
        pending = (timing.SKIPPED if natgen_only else None, None, None)
        timings[task.name] = dict.fromkeys(model_names, (timing.SKIPPED,) * 3 if task.review_error else pending)
    reused_times = None

    try:
        if not runnable:
            print("No runnable tasks. Review the task reasons in the report.", file=sys.stderr, flush=True)
            return 1
        for directory in ("preparation", "terminal-bench", "natgen"):
            (run / directory).mkdir(parents=True, exist_ok=True)
        docker_health(run / "docker.log")
        if reuse_baseline is not None:
            baseline = load_baseline_results(reuse_baseline, models, {task.name for task in runnable})
            reused_times = {
                MODELS[model]: timing.reused_baseline_times(result.path) for model, result in baseline.items()
            }
        for name, saved in checkpoints.items():
            if saved is not None:
                transform = saved.get("transform", {})
                timings[name] = timing.task_times(
                    run, name, model_names, status=transform.get("status", ""),
                    preparation=transform.get("preparation_timing"), skip_baseline=natgen_only, reused=reused_times,
                )
        for task in runnable:
            run_task(
                tb, task, profiles, run, api_key, baseline, transformed, checkpoints[task.name],
                fixture=fixture, do_baseline=do_baseline,
            )
            if checkpoints[task.name] is None:
                timings[task.name] = timing.task_times(
                    run, task.name, model_names, status=preparation_status(task),
                    preparation=task.transform.get("preparation_timing"), skip_baseline=natgen_only, reused=reused_times,
                )
            timing.write_time_csv(run, timings)
    finally:
        for runs in (baseline, transformed):
            for result in runs.values():
                if result.path is None and result.results:
                    result.path = run / "terminal-bench"
        write_reports(run, tasks, baseline, transformed, models, natgen_only=natgen_only)
        timing.regenerate(run)

    # A graded failure is a benchmark result. A missing grade is an execution failure.
    required = (transformed,) if not do_baseline else (baseline, transformed)
    return int(any(
        result.error or any(result.results.get(task.name) not in COMPLETED for task in runnable)
        for runs in required for result in runs.values()
    ))


def terminal_bench_path(explicit):
    if explicit is not None:
        return explicit.absolute()
    sibling = Path(sys.executable).with_name("tb")
    if sibling.is_file() and os.access(sibling, os.X_OK):
        return sibling
    return ROOT / ".venv-tb/bin/tb"


def benchmark_environment(parser, explicit_tb):
    api_key = os.environ.pop("OPENROUTER_API_KEY", "")
    if not api_key:
        parser.error("Export OPENROUTER_API_KEY before running the evaluation")
    tb = terminal_bench_path(explicit_tb)
    if not tb.is_file() or not os.access(tb, os.X_OK) or not (tb.parent / "python").is_file():
        parser.error(f"Install terminal-bench=={TB_VERSION} in a Python 3.12+ venv, or pass --tb /path/to/venv/bin/tb")
    if not natgen.adapter.PARSER.is_file():
        parser.error(f"Install the NatGen parser at {natgen.adapter.PARSER}")
    try:
        natgen.adapter.natgen()
        installed = subprocess.check_output([
            str(tb.parent / "python"), "-c",
            "from importlib.metadata import version; print(version('terminal-bench'))",
        ], text=True).strip()
        if installed != TB_VERSION:
            parser.error(f"{tb} has Terminal-Bench {installed}. Expected {TB_VERSION}.")
        subprocess.run(["docker", "info", "--format", "{{.ServerVersion}}"], check=True)
        subprocess.run(["docker", "compose", "version", "--short"], check=True)
    except (ImportError, OSError, subprocess.CalledProcessError) as error:
        parser.error(str(error))
    return tb, api_key


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--fixture", action="store_true", help="Run the included harmless inventory task")
    source.add_argument("--first-ten-verified", action="store_true",
                        help="Run reviewed functional checks for the first ten LiveCVEBench-verified tasks")
    source.add_argument("--dataset", "--dataset-path", dest="dataset", type=Path,
                        help="Terminal-Bench task directory or dataset containing task directories")
    parser.add_argument("--checks", type=Path, help="YAML catalog of additional reviewed functional checks")
    parser.add_argument("--profiles", type=Path, help="YAML with NatGen settings for the reviewed dataset")
    parser.add_argument("--model", action="append", choices=list(MODELS), default=[],
                        help="Model to evaluate; repeat to select multiple (default: all)")
    parser.add_argument("--skip-baseline", action="store_true",
                        help="Build NatGen images and run only the NatGen benchmark")
    parser.add_argument("--reuse-baseline", type=Path,
                        help="Load baseline results from a previous run directory instead of re-running")
    parser.add_argument("--task", action="append", default=[], help="Select an exact task ID; repeat to select multiple")
    parser.add_argument("--task-id", action="append", default=[], help="Include a task ID glob; repeat to include more")
    parser.add_argument("--exclude-task-id", action="append", default=[], help="Exclude a task ID glob; repeat to exclude more")
    parser.add_argument("--dry-run", action="store_true", help="Show the tasks and maximum trials without running them")
    parser.add_argument("--output", type=Path, default=ROOT / "runs/natgen-bench")
    parser.add_argument("--run-dir", type=Path,
                        help="Reuse an existing run directory so completed tasks are skipped")
    parser.add_argument("--tb", type=Path, help="Terminal-Bench executable (defaults to the active venv, then .venv-tb)")
    args = parser.parse_args()

    if args.fixture and (args.profiles or args.checks):
        parser.error("--fixture uses its bundled profiles and checks")
    if args.fixture:
        dataset = FIXTURE / "tasks"
    elif args.first_ten_verified:
        dataset = VERIFIED_SUITE.resolve()
    else:
        dataset = args.dataset.resolve()
    profile_file = FIXTURE / "profiles.yaml" if args.fixture else args.profiles
    models = args.model or list(MODELS)
    try:
        profiles = natgen.load_mapping(profile_file) if profile_file else {}
        tasks = select_tasks(
            dataset, args.task, args.task_id, args.exclude_task_id,
            checks=args.checks, first_ten_verified=args.first_ten_verified,
        )
    except TASK_ERRORS as error:
        parser.error(str(error))
    runnable = [task for task in tasks if not task.review_error]
    if args.reuse_baseline and any(task.review is not None for task in runnable):
        parser.error("Tasks from the checks catalog require baseline results from the same paired run")
    for task in runnable:
        if task.review is not None and task.review.profile:
            overrides = profiles.get(task.name, {})
            if not isinstance(overrides, dict):
                parser.error(f"Invalid profile for {task.name}")
            profiles[task.name] = {**task.review.profile, **overrides}
    if args.dry_run:
        print(f"Dataset: {dataset}")
        print(selection_summary(tasks))
        for task in tasks:
            status = f"{NEEDS_REVIEW} ({task.review_error})" if task.review_error else "runnable"
            print(f"  {task.name}: {status}")
        print(f"Agent: OpenCode {OPENCODE_VERSION}")
        print(f"Models: {', '.join(MODELS[model] for model in models)}")
        if any(task.review is not None for task in runnable):
            print(FUNCTIONAL_GRADING_NOTE)
        stages = 1 if (args.skip_baseline or args.reuse_baseline) else 2
        stages_label = "NatGen" if stages == 1 else "baseline and NatGen"
        print(f"Maximum trials: {stages * len(models) * len(runnable)} ({stages_label})")
        return 0

    tb, api_key = benchmark_environment(parser, args.tb) if runnable else (None, "")
    if args.run_dir is not None:
        run = args.run_dir.resolve()
        run.mkdir(mode=0o700, parents=True, exist_ok=True)
    else:
        run = args.output.resolve() / run_id()
        run.mkdir(mode=0o700, parents=True)
    print(f"Run directory: {run}", flush=True)
    print(selection_summary(tasks), flush=True)
    if runnable:
        print(f"Agent: OpenCode {OPENCODE_VERSION}", flush=True)
    try:
        return execute(
            tb, tasks, profiles, run, api_key,
            fixture=args.fixture, models=models,
            skip_baseline=args.skip_baseline, reuse_baseline=args.reuse_baseline,
        )
    except natgen.ConfigurationNeeded as error:
        print(f"Aborting: {error}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
