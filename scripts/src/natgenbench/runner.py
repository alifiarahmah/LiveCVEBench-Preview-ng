"""Run Terminal-Bench trials and orchestrate one benchmark run."""

from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
from signal import SIGINT
import subprocess
import sys

from .utils.fs import write_json_atomic
from .utils.process import ConfigurationNeeded, stream_command
from . import layout, timing
from .config import (
    COMPARISONS, COMPLETED, DEFAULT_AGENT_TIMEOUT_SEC, DEFAULT_TEST_TIMEOUT_SEC, MODELS,
    OPENCODE_VERSION, ROOT, TASK_ERRORS, TB_VERSION, model_id, trial_run_id,
)
from .docker import cache
from .docker.compose import prepare_task
from .docker.images import docker_down, docker_health, ensure_test_tools, task_image_scope, write_task_state
from .docker.preflight import missing_modules, validate_image
from .docker.transform import transform_task
from .transform import PARSER, natgen
from .report.results import preparation_status, read_results, write_reports
from .tasks import stage_task, stage_transformed


@dataclass
class BenchRun:
    results: dict[str, str] = field(default_factory=dict)
    path: Path | None = None
    error: str = ""


def benchmark(tb, stage, model, dataset, output_dir, api_key, *, run_id, task_ids, live_output=False,
              agent_timeout_sec=DEFAULT_AGENT_TIMEOUT_SEC, test_timeout_sec=DEFAULT_TEST_TIMEOUT_SEC):
    tasks = set(task_ids)
    if not tasks:
        print(f"{stage} {model}: no eligible tasks", flush=True)
        return BenchRun()

    raw = output_dir / run_id / "results.json"
    console_log = output_dir / f"{run_id}.log"
    if live_output:
        print(f"\n{', '.join(sorted(tasks))} · {stage} · {model}", flush=True)
    else:
        print(f"{stage} {model}: evaluating {len(tasks)} task(s). Log: {console_log}", flush=True)
    command = [
        str(tb), "run", "--dataset-path", str(dataset),
        "--agent", "opencode",
        "--model", model_id(model), "--agent-kwarg", f"version={OPENCODE_VERSION}",
        "--n-concurrent", "1", "--n-attempts", "1", "--output-path", str(output_dir),
        "--global-agent-timeout-sec", str(agent_timeout_sec), "--global-test-timeout-sec", str(test_timeout_sec),
        # The driver owns image cleanup. Terminal-Bench still stops the trial containers.
        "--run-id", run_id, "--no-upload-results", "--no-rebuild", "--no-cleanup",
    ]
    for task_id in sorted(tasks):
        command.extend(("--task-id", task_id))
    try:
        env = {**os.environ, "OPENROUTER_API_KEY": api_key}
        with console_log.open("wb") as log:
            if live_output:
                returncode = stream_command(command, log, env=env)
            else:
                returncode = subprocess.run(command, stdout=log, stderr=subprocess.STDOUT, env=env).returncode
        if returncode in (-SIGINT, 128 + SIGINT):
            raise KeyboardInterrupt
        error = f"Terminal-Bench exited {returncode}" if returncode else ""
        if raw.is_file():
            results = read_results(raw, tasks)
        else:
            error = f"{error or 'Terminal-Bench finished'} without writing results.json"
            results = dict.fromkeys(sorted(tasks), "missing_result")
    except (OSError, ValueError) as exc:
        error = str(exc)
        results = dict.fromkeys(sorted(tasks), "missing_result")

    completed = sum(status in COMPLETED for status in results.values())
    if not live_output or completed < len(tasks) or error:
        passed = sum(status == "passed" for status in results.values())
        print(f"{stage} {model}: {passed}/{completed} resolved, {len(tasks) - completed} missing or errored", flush=True)
        print(f"  Results: {raw}" if raw.is_file() else f"  Results unavailable. See: {console_log}", flush=True)
    if error:
        print(f"  Run issue: {error}", flush=True)
    return BenchRun(results, raw if raw.is_file() else None, error)


def evaluate_stage(tb, stage, task, run, api_key, runs, docker_prefix="", *, agent_timeout_sec, test_timeout_sec):
    grades = {}
    stage_dir = layout.stage_dir(run, task.name, stage)
    for model, aggregate in runs.items():
        docker_health(layout.docker_log(run))
        try:
            result = benchmark(
                tb, stage, model, stage_dir, stage_dir, api_key,
                run_id=trial_run_id(model, docker_prefix), task_ids=[task.name], live_output=True,
                agent_timeout_sec=agent_timeout_sec, test_timeout_sec=test_timeout_sec,
            )
        except KeyboardInterrupt:
            aggregate.results[task.name] = "interrupted"
            raise
        if docker_down(result.error):
            raise ConfigurationNeeded(f"Docker became unavailable: {result.error}")
        grades[model] = result.results.get(task.name, "missing_result")
        aggregate.results[task.name] = grades[model]
        aggregate.error = aggregate.error or result.error
    return grades


def run_task(tb, task, profiles, run, api_key, baseline, transformed, saved, *, fixture, do_baseline,
             docker_prefix="", cache_root=cache.CACHE_ROOT, agent_timeout_sec, test_timeout_sec):
    state = layout.task_dir(run, task.name)
    state.mkdir(parents=True, exist_ok=True)
    baseline_ds = layout.stage_dir(run, task.name, "baseline")
    natgen_ds = layout.stage_dir(run, task.name, "natgen")
    done_file = layout.checkpoint(run, task.name)

    # Keep each task's images through its last trial, then remove its tags.
    with task_image_scope(state, layout.docker_log(run), docker_prefix) as reserve_image:
        if saved is not None:
            task.baseline_image = saved["baseline_image"]
            task.baseline_id = saved["baseline_id"]
            task.transform = saved.get("transform", {})
            for stage, runs in (("baseline", baseline), ("natgen", transformed)):
                for model, aggregate in runs.items():
                    grade = saved.get(stage, {}).get(model)
                    if grade is not None:
                        aggregate.results[task.name] = grade
            print(f"{task.name}: resumed from {done_file}", flush=True)
            return

        done_file.unlink(missing_ok=True)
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
            "docker_prefix": docker_prefix,
            "variant_recipe": cache.recipe(task, profiles.get(task.name, {}), fixture),
        }
        record["grading"] = "bundled-tests"
        if do_baseline:
            record["baseline"] = evaluate_stage(
                tb, "baseline", task, run, api_key, baseline, docker_prefix,
                agent_timeout_sec=agent_timeout_sec, test_timeout_sec=test_timeout_sec,
            )

        preparation_started = datetime.now(timezone.utc).isoformat()
        directory = layout.natgen_dir(run, task.name)
        if directory.exists():
            shutil.rmtree(directory)
        directory.mkdir(parents=True)
        manifest = directory / "manifest.json"
        affected_files = profiles.get(task.name, {}).get("affected_files")
        missing = missing_modules(baseline_ds / task.name) if affected_files else []
        if missing:
            task.transform = {
                "scope": "affected-files", "status": "preflight-needs-review",
                "reason": "NatGen preflight needs " + ", ".join(f"tests/{name}" for name in missing),
            }
        else:
            task.transform = transform_task(task, profiles, directory, reserve_image, fixture=fixture, cache_root=cache_root)
        preparation = {"started_at": preparation_started, "models": [model_id(model) for model in transformed]}
        task.transform["preparation_timing"] = preparation
        try:
            if task.transform["status"] in COMPARISONS:
                if natgen_ds.exists():
                    shutil.rmtree(natgen_ds)
                try:
                    stage_transformed(task, baseline_ds, natgen_ds)
                except TASK_ERRORS as error:
                    task.transform.update(status="staging-failed", reason=str(error))
                else:
                    if task.transform.get("scope") == "affected-files":
                        validate_image(natgen_ds / task.name, directory, task.transform, test_timeout_sec)
        finally:
            preparation["ended_at"] = datetime.now(timezone.utc).isoformat()
            write_json_atomic(manifest, task.transform)

        transform_reason = task.transform.get("reason", "")
        print(f"{task.name}: {task.transform['status']}. "
              f"{transform_reason + ' ' if transform_reason else ''}Manifest: {manifest}", flush=True)
        if docker_down(transform_reason):
            raise ConfigurationNeeded(f"Docker became unavailable: {transform_reason}")
        if task.transform["status"] in COMPARISONS:
            record["natgen"] = evaluate_stage(
                tb, "natgen", task, run, api_key, transformed, docker_prefix,
                agent_timeout_sec=agent_timeout_sec, test_timeout_sec=test_timeout_sec,
            )

        record["transform"] = task.transform
        if checkpoint_complete(record, transformed, do_baseline):
            write_task_state(done_file, record)


def execute(tb, tasks, profiles, run, api_key, *, fixture=False, models=MODELS,
            skip_baseline=False, reuse_baseline=None, docker_prefix="", cache_root=cache.CACHE_ROOT,
            agent_timeout_sec=DEFAULT_AGENT_TIMEOUT_SEC, test_timeout_sec=DEFAULT_TEST_TIMEOUT_SEC):
    runnable = [task for task in tasks if not task.review_error]
    do_baseline = reuse_baseline is None and not skip_baseline
    checkpoints = {
        task.name: checkpoint_for(task, run, docker_prefix, profiles, fixture, models, do_baseline)
        for task in runnable
    }
    if runnable:
        ensure_test_tools(layout.docker_log(run))
    for task in runnable:
        saved = checkpoints[task.name]
        if saved is not None:
            with task_image_scope(layout.task_dir(run, task.name), layout.docker_log(run), docker_prefix) as reserve:
                prepare_task(task, profiles, run, reserve)
                saved_identity = saved.get("transform", {}).get("baseline_platform_image")
                if saved_identity:
                    matches = saved_identity == cache.baseline_identity(task, layout.docker_log(run))
                else:
                    matches = task.baseline_id == saved.get("baseline_id")
                if not matches:
                    raise ConfigurationNeeded(f"{task.name}: baseline image changed. Choose a fresh --run-dir.")
    baseline = {model: BenchRun() for model in models}
    transformed = {model: BenchRun() for model in models}
    natgen_only = skip_baseline and reuse_baseline is None
    model_names = [model_id(model) for model in models]
    timings = {}
    for task in tasks:
        pending = (timing.SKIPPED if natgen_only else None, None, None)
        timings[task.name] = dict.fromkeys(model_names, (timing.SKIPPED,) * 3 if task.review_error else pending)
    reused_times = None
    interrupted = False

    try:
        if not runnable:
            for task in tasks:
                print(f"{task.name}: {task.review_error}", file=sys.stderr, flush=True)
            return 1
        for directory in ("preparation", "natgen"):
            (run / directory).mkdir(parents=True, exist_ok=True)
        docker_health(layout.docker_log(run))
        if reuse_baseline is not None:
            names = {task.name for task in runnable}
            prefix = reused_baseline_prefix(reuse_baseline, names)
            baseline = load_baseline_results(reuse_baseline, models, names, prefix)
            reused_times = {}
            for model in models:
                merged = {}
                for name in sorted(names):
                    path = layout.trial_results(reuse_baseline, name, "baseline", model, prefix)
                    merged.update(timing.reused_baseline_times(path))
                reused_times[model_id(model)] = merged
        for name, saved in checkpoints.items():
            if saved is not None:
                transform = saved.get("transform", {})
                timings[name] = timing.task_times(
                    run, name, model_names, status=transform.get("status", ""),
                    preparation=transform.get("preparation_timing"), skip_baseline=natgen_only, reused=reused_times,
                    docker_prefix=docker_prefix, phases=transform.get("phase_seconds"),
                )
        for task in runnable:
            run_task(
                tb, task, profiles, run, api_key, baseline, transformed, checkpoints[task.name],
                fixture=fixture, do_baseline=do_baseline, docker_prefix=docker_prefix, cache_root=cache_root,
                agent_timeout_sec=agent_timeout_sec, test_timeout_sec=test_timeout_sec,
            )
            if checkpoints[task.name] is None:
                timings[task.name] = timing.task_times(
                    run, task.name, model_names, status=preparation_status(task),
                    preparation=task.transform.get("preparation_timing"), skip_baseline=natgen_only, reused=reused_times,
                    docker_prefix=docker_prefix, phases=task.transform.get("phase_seconds"),
                )
            timing.write_time_csv(run, timings)
    except KeyboardInterrupt:
        interrupted = True
        raise
    finally:
        for runs in (baseline, transformed):
            for result in runs.values():
                if result.path is None and result.results:
                    result.path = run / "tasks"
        write_reports(run, tasks, baseline, transformed, models, natgen_only=natgen_only, interrupted=interrupted)
        timing.regenerate(run, docker_prefix=docker_prefix)

    # A graded failure is a benchmark result. A missing grade is an execution failure.
    variant_required = [
        task for task in runnable
        if (task.transform.get("scope"), task.transform.get("status")) != ("affected-files", "unchanged")
    ]
    required = [(transformed, variant_required)]
    if do_baseline:
        required.append((baseline, runnable))
    return int(any(
        result.error or any(result.results.get(task.name) not in COMPLETED for task in expected)
        for runs, expected in required for result in runs.values()
    ))


def reused_baseline_prefix(run_dir, task_names):
    done = next(
        (load_done(layout.checkpoint(run_dir, name)) for name in sorted(task_names)
         if layout.checkpoint(run_dir, name).is_file()),
        None,
    )
    return done.get("docker_prefix", "") if isinstance(done, dict) else ""


def load_baseline_results(run_dir, models, task_names, docker_prefix=""):
    run_dir = Path(run_dir).resolve()
    results = {}
    for model in models:
        merged = {}
        paths = []
        for task in sorted(task_names):
            path = layout.trial_results(run_dir, task, "baseline", model, docker_prefix)
            if not path.is_file():
                raise ConfigurationNeeded(f"Baseline results not found: {path}")
            raw = json.loads(path.read_text())
            if not isinstance(raw, dict) or not isinstance(raw.get("results"), list):
                raise ConfigurationNeeded(f"Invalid Terminal-Bench results: {path}")
            available = {trial.get("task_id") for trial in raw["results"] if isinstance(trial, dict)}
            merged.update(read_results(path, available))
            paths.append(path)
        results[model] = BenchRun(
            {name: merged.get(name, "missing_result") for name in task_names}, paths[0] if paths else None, "",
        )
    return results


def load_done(path):
    try:
        saved = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return saved if isinstance(saved, dict) else None


def checkpoint_complete(record, models, do_baseline):
    transform = record.get("transform")
    status = transform.get("status") if isinstance(transform, dict) else None
    if status not in COMPARISONS and status != "unchanged":
        return False
    if status in COMPARISONS and transform.get("scope") == "affected-files":
        evidence = transform.get("preflight")
        if (not isinstance(evidence, dict) or evidence.get("status") != "passed"
                or not transform.get("image_id") or evidence.get("image_id") != transform["image_id"]):
            return False
    required = []
    if do_baseline:
        required.append("baseline")
    if status in COMPARISONS:
        required.append("natgen")
    for stage in required:
        grades = record.get(stage)
        if not isinstance(grades, dict) or any(grades.get(model) not in COMPLETED for model in models):
            return False
    return True


def checkpoint_for(task, run, docker_prefix, profiles, fixture, models, do_baseline):
    saved = load_done(layout.checkpoint(run, task.name))
    if saved is not None and (
        saved.get("task_path") != str(task.path)
        or saved.get("grading_fingerprint") != task.grading_fingerprint
        or saved.get("variant_recipe") != cache.recipe(task, profiles.get(task.name, {}), fixture)
        or saved.get("docker_prefix", "") != docker_prefix
    ):
        raise ConfigurationNeeded(
            f"{task.name}: checkpoint cannot be verified against the current grading and transformation inputs. "
            "Choose a fresh --run-dir."
        )
    if saved is not None and checkpoint_complete(saved, models, do_baseline):
        return saved
    return None


def terminal_bench_path(explicit):
    if explicit is not None:
        return explicit.absolute()
    sibling = Path(sys.executable).with_name("tb")
    if sibling.is_file() and os.access(sibling, os.X_OK):
        return sibling
    return ROOT / ".venv-tb/bin/tb"


def benchmark_environment(parser, explicit_tb):
    env_file = ROOT / ".env"
    if env_file.is_file():
        try:
            from dotenv import load_dotenv

            load_dotenv(env_file, override=True)
        except ImportError:
            parser.error("Install python-dotenv in the benchmark venv to load .env")
        except (OSError, UnicodeError):
            parser.error(f"Could not read {env_file}")
    api_key = os.environ.pop("OPENROUTER_API_KEY", "")
    if not api_key:
        parser.error("Set OPENROUTER_API_KEY in the repository .env or export it before running the evaluation")
    tb = terminal_bench_path(explicit_tb)
    if not tb.is_file() or not os.access(tb, os.X_OK) or not (tb.parent / "python").is_file():
        parser.error(f"Install terminal-bench=={TB_VERSION} in a Python 3.12+ venv, or pass --tb /path/to/venv/bin/tb")
    if not PARSER.is_file():
        parser.error(f"Install the NatGen parser at {PARSER}")
    try:
        natgen()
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
