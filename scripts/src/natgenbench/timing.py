"""Write time.csv for a NatGen benchmark run, including runs moved after completion.

Also reports suite timings from raw Terminal Bench run directories:

    python scripts/natgen_bench.py time --baseline RUN --baked RUN --output-dir DIR
"""

import argparse
import csv
from datetime import datetime, timezone
from pathlib import Path
import sys
from tempfile import NamedTemporaryFile

from . import layout
from .config import trial_run_id
from .utils.fs import read_json


PHASES = ("extraction", "transformation", "image_build", "validation")
COLUMNS = ("task", "model", "baseline_tb", "natgen_preparation", "natgen_tb", *(f"{phase}_seconds" for phase in PHASES))
SKIPPED = "Skipped"
BUILD_OK = {"validated", "built-unverified"}


def read_record(path):
    return read_json(path)


def timestamp(value):
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo is not None:
                return parsed
        except ValueError:
            pass
    return None


def elapsed(start, end):
    if start is not None and end is not None and end >= start:
        return (end - start).total_seconds()
    return None


def tb_times(run, stage, model, task, docker_prefix=""):
    path = layout.trial_metadata(run, task, stage, model, docker_prefix)
    if not path.is_file():
        path = layout.legacy_trial_metadata(run, task, stage, model, docker_prefix)
    if not path.is_file():
        legacy = run / "terminal-bench"
        suffix = f"-{stage}-{trial_run_id(model)}-{task}"
        matches = list(legacy.glob(f"*{suffix}/run_metadata.json"))
        if len(matches) != 1:
            return None, None
        path = matches[0]
    record = read_record(path)
    return timestamp(record.get("start_time")), timestamp(record.get("end_time"))


def reused_baseline_times(path):
    """A reused batch has one TB run for several tasks. Use each trial's own interval."""
    try:
        metadata = read_record(path.parent / "run_metadata.json")
    except (OSError, ValueError):
        metadata = {}
    tasks = metadata.get("task_ids")
    if metadata.get("dataset_size") == 1 and isinstance(tasks, list) and len(tasks) == 1:
        return {tasks[0]: elapsed(timestamp(metadata.get("start_time")), timestamp(metadata.get("end_time")))}
    return {
        trial["task_id"]: elapsed(timestamp(trial.get("trial_started_at")), timestamp(trial.get("trial_ended_at")))
        for trial in read_record(path).get("results", [])
        if isinstance(trial, dict) and isinstance(trial.get("task_id"), str)
    }


def task_times(run, task, models, *, status="", preparation=None, skip_baseline=False, reused=None,
               docker_prefix="", phases=None):
    """Return three durations for each model. Preparation is shared by the task."""
    if status == "needs-review":
        return dict.fromkeys(models, (SKIPPED,) * 3)
    if status == "preparation-failed":
        return {
            model: (reused.get(model, {}).get(task) if reused else SKIPPED, SKIPPED, SKIPPED)
            for model in models
        }

    preparation = preparation or {}
    phase_models = preparation.get("models") or models
    variant_skipped = status not in {"", "not_run"} and status not in BUILD_OK
    baseline = {}
    variants = {}
    for model in dict.fromkeys([*phase_models, *models]):
        if not skip_baseline and reused is None:
            baseline[model] = tb_times(run, "baseline", model, task, docker_prefix)
        if not variant_skipped:
            variants[model] = tb_times(run, "natgen", model, task, docker_prefix)

    # The runner evaluates the models sequentially, in selection order.
    start = baseline[phase_models[-1]][1] if baseline else None
    start = start or timestamp(preparation.get("started_at"))
    end = variants[phase_models[0]][0] if variants else None
    end = end or timestamp(preparation.get("ended_at"))
    if end is None and variant_skipped:
        manifest = run / "natgen" / task / "manifest.json"
        if manifest.is_file():
            end = datetime.fromtimestamp(manifest.stat().st_mtime, timezone.utc)
    prep = elapsed(start, end)

    rows = {}
    for model in models:
        original = SKIPPED
        if reused is not None:
            original = reused.get(model, {}).get(task)
        elif not skip_baseline:
            original = elapsed(*baseline[model])
        variant = SKIPPED if variant_skipped else elapsed(*variants[model])
        rows[model] = (original, prep, variant, *((phases or {}).get(name) for name in PHASES))
    return rows


def format_time(seconds):
    if seconds is None or seconds == SKIPPED:
        return seconds
    hours, remainder = divmod(round(seconds), 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours}:{minutes:02d}:{seconds:02d}"


def format_values(values):
    return [*map(format_time, values[:3]), *(f"{v:.3f}" if v is not None else "" for v in values[3:])]


def write_time_csv(run, timings):
    """Atomically publish the current table. Only measured times contribute to totals."""
    totals = {}
    output = NamedTemporaryFile(mode="w", dir=run, prefix=".time-", newline="", encoding="utf-8", delete=False)
    temporary = Path(output.name)
    try:
        with output:
            writer = csv.writer(output)
            writer.writerow(COLUMNS)
            for task, model_rows in timings.items():
                for model, values in model_rows.items():
                    values = (*values, *(None for _ in range(len(COLUMNS) - 2 - len(values))))
                    writer.writerow([task, model, *format_values(values)])
                    total = totals.setdefault(model, [None] * (len(COLUMNS) - 2))
                    for index, value in enumerate(values):
                        if isinstance(value, (float, int)):
                            total[index] = (total[index] or 0) + value
            for model, values in totals.items():
                writer.writerow(["Total", model, *format_values(values)])
        temporary.replace(run / "time.csv")
    finally:
        temporary.unlink(missing_ok=True)


def regenerate(run, *, docker_prefix=""):
    with (run / "results.csv").open(newline="", encoding="utf-8") as report:
        tasks = {}
        for row in csv.DictReader(report):
            tasks.setdefault(row["task"], []).append(row)

    timings = {}
    reused_files = {}
    for task, rows in tasks.items():
        models = [row["model"] for row in rows]
        reused = {}
        for row in rows:
            path = Path(row.get("baseline_results", ""))
            if path.name == "results.json":
                if path not in reused_files:
                    reused_files[path] = reused_baseline_times(path)
                reused[row["model"]] = reused_files[path]
        checkpoint = layout.checkpoint(run, task)
        checkpoint = read_record(checkpoint if checkpoint.is_file() else layout.legacy_checkpoint(run, task))
        transform = checkpoint.get("transform") or read_record(run / "natgen" / task / "manifest.json")
        status = rows[0]["natgen_status"]
        if status == "not_run":
            status = transform.get("status", status)
        timings[task] = task_times(
            run, task, models, status=status,
            preparation=transform.get("preparation_timing"), skip_baseline="baseline" not in rows[0],
            reused=reused or None, docker_prefix=checkpoint.get("docker_prefix", docker_prefix),
            phases=transform.get("phase_seconds"),
        )
    write_time_csv(run, timings)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_dir", type=Path, nargs="?", help="Run directory containing results.csv")
    parser.add_argument("--baseline", type=Path, help="Terminal Bench run directory to time as a suite")
    parser.add_argument("--baked", type=Path, help="Second run directory for a paired comparison")
    parser.add_argument("--output-dir", type=Path, help="Destination for tasks.csv and summary.json")
    parser.add_argument("--watch", action="store_true", help="Wait for run completion before writing the report")
    args = parser.parse_args(argv)
    if args.baseline is not None:
        if args.run_dir is not None or args.output_dir is None:
            parser.error("--baseline needs --output-dir and no run_dir")
        from .report.suite import main as suite_main

        return suite_main([
            "--baseline", str(args.baseline), "--output-dir", str(args.output_dir),
            *(["--baked", str(args.baked)] if args.baked else []),
            *(["--watch"] if args.watch else []),
        ])
    if args.run_dir is None:
        parser.error("Give a run directory, or --baseline with --output-dir")
    try:
        regenerate(args.run_dir.resolve())
    except (OSError, KeyError, csv.Error) as error:
        parser.exit(1, f"Could not generate time.csv: {error}\n")
    print(args.run_dir / "time.csv")
    return 0


if __name__ == "__main__":
    sys.exit(main())
