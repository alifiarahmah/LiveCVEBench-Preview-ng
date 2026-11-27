#!/usr/bin/env python3
"""Report all verified task timings from one or two Terminal Bench run directories."""

import argparse
from collections import defaultdict
import csv
from datetime import datetime
import errno
import json
import os
from pathlib import Path
from statistics import median
import sys
from tempfile import TemporaryDirectory
import time


DATASET = Path(__file__).resolve().parents[1] / "tasks" / "LiveCVEBench-verified"
SETTINGS = ("agent_name", "model_name", "agent_kwargs", "n_attempts",
            "n_concurrent_trials", "no_rebuild", "cleanup")


def seconds(record, start, end):
    try:
        a, b = (datetime.fromisoformat(record[key].replace("Z", "+00:00")) for key in (start, end))
        elapsed = (b - a).total_seconds()
        return elapsed if elapsed > 0 else None
    except (AttributeError, KeyError, TypeError, ValueError):
        return None


def read_json(path):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return {}


def load_run(directory):
    metadata = read_json(directory / "run_metadata.json")
    results = read_json(directory / "results.json")
    trials = defaultdict(list)
    for trial in results.get("results", []):
        trials[trial["task_id"]].append(trial)
    return metadata, trials


def task_measurement(trials, attempts):
    elapsed = [seconds(t, "trial_started_at", "trial_ended_at") for t in trials]
    testing = [seconds(t, "test_started_at", "test_ended_at") for t in trials]
    outcomes = [t.get("parser_results") or {} for t in trials]
    if not trials:
        status = "missing"
    elif len(trials) != attempts or len({t.get("trial_name") for t in trials}) != len(trials):
        status = "attempt count mismatch"
    elif any(t.get("is_resolved") is not True or t.get("failure_mode") not in ("unset", "none")
             for t in trials) or any(set(o.values()) != {"passed"} for o in outcomes):
        status = "failed"
    elif None in elapsed or None in testing:
        status = "missing timing"
    elif any(o != outcomes[0] for o in outcomes):
        status = "test outcomes changed"
    else:
        status = "passed"
    return {
        "status": status,
        "attempts": len(trials),
        "trial_seconds": median(elapsed) if elapsed and None not in elapsed else None,
        "test_seconds": median(testing) if testing and None not in testing else None,
    }, outcomes[0] if outcomes else {}


def report(tasks, runs, output):
    rows = []
    summary = {"expected_tasks": len(tasks), "runs": {}}
    for label, (meta, trials) in runs.items():
        summary["runs"][label] = {
            "run_id": meta.get("run_id"),
            "tasks_seen": len(tasks.keys() & trials.keys()),
            "unexpected_tasks": sorted(trials.keys() - tasks.keys()),
            "wall_seconds": seconds(meta, "start_time", "end_time"),
            "settings": {key: meta.get(key) for key in SETTINGS},
        }
    paired = "baked" in runs
    mismatches = [key for key in SETTINGS if paired and
                  runs["baseline"][0].get(key) != runs["baked"][0].get(key)]
    summary["mismatched_settings"] = mismatches
    valid = all(r["wall_seconds"] and not r["unexpected_tasks"] for r in summary["runs"].values())
    for task, setup in tasks.items():
        row = {"task_id": task, "checkout_test_setup": setup}
        outcomes = {}
        for label, (meta, trials) in runs.items():
            observation, outcomes[label] = task_measurement(trials.get(task, []), meta.get("n_attempts", 1))
            row.update({f"{label}_{key}": value for key, value in observation.items()})
        ok = all(row[f"{label}_status"] == "passed" for label in runs)
        if paired:
            ok = ok and not mismatches and outcomes["baseline"] == outcomes["baked"]
            row["comparable"] = ok
            for phase in ("trial", "test"):
                row[f"{phase}_seconds_saved"] = (
                    row[f"baseline_{phase}_seconds"] - row[f"baked_{phase}_seconds"] if ok else None
                )
        valid = valid and ok
        rows.append(row)
    summary["complete_and_valid"] = bool(valid)
    if paired and valid:
        before, after = (summary["runs"][key]["wall_seconds"] for key in ("baseline", "baked"))
        summary["suite_seconds_saved"] = before - after
        summary["suite_percent_saved"] = 100 * (before - after) / before
    try:
        output.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=output) as temp:
            staged = Path(temp)
            with (staged / "tasks.csv").open("w", newline="") as stream:
                writer = csv.DictWriter(stream, fieldnames=rows[0].keys())
                writer.writeheader()
                writer.writerows(rows)
                stream.flush()
                os.fsync(stream.fileno())
            with (staged / "summary.json").open("w") as stream:
                json.dump(summary, stream, indent=2)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            for name in ("tasks.csv", "summary.json"):
                (staged / name).replace(output / name)
    except OSError as error:
        if error.errno == errno.ENOSPC:
            sys.exit(f"No space left while writing the report under {output}. "
                     "Check free blocks (df -h) and inodes (df -i), or select another filesystem with --output-dir.")
        sys.exit(f"Could not write report under {output}: {error}")
    coverage = ", ".join(f"{label} {run['tasks_seen']}/{len(rows)}" for label, run in summary["runs"].items())
    print(f"Task IDs with recorded trials: {coverage}. Report: {output}")
    if not valid:
        print("Incomplete or invalid timing data. See summary.json and the status columns in tasks.csv.", file=sys.stderr)
    return 0 if valid else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, required=True, help="Terminal Bench run directory")
    parser.add_argument("--baked", type=Path, help="Second run directory for a paired comparison")
    parser.add_argument("--output-dir", type=Path, required=True, help="Destination for tasks.csv and summary.json")
    parser.add_argument("--watch", action="store_true", help="Wait for run completion before writing the report")
    args = parser.parse_args()
    paths = {"baseline": args.baseline}
    if args.baked:
        if args.baked.resolve() == args.baseline.resolve():
            parser.error("Specify two distinct runs for a comparison.")
        paths["baked"] = args.baked
    if not args.watch:
        for label, directory in paths.items():
            for filename in ("run_metadata.json", "results.json"):
                if not (directory / filename).is_file():
                    parser.error(f"--{label}: missing {directory / filename}. "
                                 "Use an actual Terminal Bench run directory. "
                                 "To list run metadata, use: find runs -name run_metadata.json")
    tasks = {}
    for marker in sorted(DATASET.glob("*/task.yaml")):
        runner = marker.with_name("run-tests.sh").read_text()
        tasks[marker.parent.name] = "shared" if "/opt/livecvebench-test-tools/bin/pytest" in runner else "task-specific"
    if not tasks:
        parser.error(f"No task definitions found under {DATASET}")
    previous = None
    while True:
        try:
            runs = {label: load_run(path) for label, path in paths.items()}
        except json.JSONDecodeError:
            if not args.watch:
                raise
            time.sleep(2)
            continue
        if not args.watch or all(meta.get("end_time") for meta, _ in runs.values()):
            return report(tasks, runs, args.output_dir)
        progress = ", ".join(f"{label} {len(tasks.keys() & trials.keys())}/{len(tasks)}"
                             for label, (_, trials) in runs.items())
        if progress != previous:
            print(progress, flush=True)
            previous = progress
        time.sleep(5)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, KeyError) as error:
        sys.exit(f"Could not read timing data: {error}")
