"""Report and export Terminal-Bench description variant grades."""

from collections import Counter
import csv
import json

from ..config import INCOMPLETE_DESCRIPTION_SUFFIX, NO_DESCRIPTION_SUFFIX
from ..descriptions import CVE
from .results import ratio


VARIANT_SUFFIXES = {
    "baseline": "",
    "incomplete": INCOMPLETE_DESCRIPTION_SUFFIX,
    "nodescription": NO_DESCRIPTION_SUFFIX,
}


def grade(trial):
    if trial is None:
        return "missing"
    failure = trial.get("failure_mode")
    if failure not in (None, "none", "unset", "agent_timeout"):
        return f"error ({failure})"
    if not isinstance(trial.get("is_resolved"), bool) or not trial.get("parser_results"):
        return f"ungraded ({failure or 'no grade'})"
    return "passed" if trial["is_resolved"] else "failed"


def read_trials(run):
    metadata = json.loads((run / "run_metadata.json").read_text())
    if not isinstance(metadata, dict):
        raise ValueError(f"{run}: invalid run metadata")
    model = metadata.get("model_name") or metadata.get("agent_name")
    selected = metadata.get("task_ids")
    if not model or not isinstance(selected, list) or not selected or metadata.get("n_attempts") != 1:
        raise ValueError(f"{run}: expected a Terminal-Bench run with selected task IDs and one attempt")
    tasks = {}
    for name in selected:
        if not isinstance(name, str) or not (match := CVE.match(name)):
            raise ValueError(f"{run}: unexpected task ID {name!r}")
        cve = match.group()
        if name[len(cve):] not in VARIANT_SUFFIXES.values():
            raise ValueError(f"{run}: unexpected task ID {name!r}")
        tasks[name] = cve
    path = run / "results.json"
    raw = json.loads(path.read_text()) if path.exists() else {"results": []}
    records = raw.get("results") if isinstance(raw, dict) else None
    if not isinstance(records, list):
        raise ValueError(f"{path}: expected a list of trial results")
    trials = {}
    for trial in records:
        if not isinstance(trial, dict):
            raise ValueError(f"{path}: invalid trial record")
        name = trial.get("task_id")
        if not isinstance(name, str) or name not in tasks or name in trials:
            raise ValueError(f"{path}: unexpected or repeated trial {name!r}")
        trials[name] = trial
    return model, tasks, trials


def read_pairs(run):
    model, tasks, trials = read_trials(run)
    variants = {}
    for name, cve in tasks.items():
        if cve != name and variants.setdefault(cve, name) != name:
            raise ValueError(f"{run}: multiple description variants for {cve}")
    rows = []
    for cve in sorted(set(tasks.values())):
        full, incomplete = [
            grade(trials.get(name)) if name in tasks else "not selected"
            for name in (cve, variants.get(cve))
        ]
        if full not in ("passed", "failed") or incomplete not in ("passed", "failed"):
            outcome = "unpaired"
        elif full == incomplete:
            outcome = "both passed" if full == "passed" else "both failed"
        else:
            outcome = "complete only" if full == "passed" else "incomplete only"
        rows.append((model, cve, full, incomplete, outcome))
    return model, rows


def write_variant_csv(run, output_dir=None):
    if not (run / "run_metadata.json").is_file():
        candidates = [path.parent for path in run.glob("*/run_metadata.json")
                      if path.with_name("results.json").is_file()]
        if not candidates:
            raise ValueError(f"{run}: no Terminal-Bench runs with results.json found")
        run = max(candidates)
    if not (run / "results.json").is_file():
        raise ValueError(f"{run}: missing results.json")
    _, tasks, trials = read_trials(run)
    rows = []
    counts = {variant: Counter() for variant in VARIANT_SUFFIXES}
    for cve in sorted(set(tasks.values())):
        row = [cve]
        for variant, suffix in VARIANT_SUFFIXES.items():
            task_id = cve + suffix
            status = grade(trials.get(task_id)) if task_id in tasks else "not selected"
            counts[variant][status] += 1
            row.append(status)
        rows.append(row)

    output = (output_dir or run) / "variant-results.csv"
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream)
        writer.writerow(("cve", *VARIANT_SUFFIXES))
        writer.writerows(rows)
        writer.writerow(("total_passed", *(count["passed"] for count in counts.values())))
        writer.writerow(("total_failed", *(count["failed"] for count in counts.values())))
        writer.writerow(("total_selected", *(len(rows) - count["not selected"] for count in counts.values())))
    print(f"Wrote {output} from {run} ({len(rows)} CVEs)")


def write_report(runs, output):
    models = set()
    rows = []
    lines = [
        "# Task description comparison", "",
        "Rates use CVEs with a grade for both descriptions. Change is incomplete minus complete.", "",
        "| Model | Graded pairs / selected CVEs | Complete success | Incomplete success | Change (pp) | Complete only | Incomplete only |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for run in runs:
        model, pairs = read_pairs(run)
        if model in models:
            raise ValueError(f"Multiple runs supplied for {model}. Supply one run per model.")
        models.add(model)
        rows.extend(pairs)
        counts = Counter(row[-1] for row in pairs)
        total = len(pairs) - counts["unpaired"]
        full = counts["both passed"] + counts["complete only"]
        incomplete = counts["both passed"] + counts["incomplete only"]
        delta = f"{100 * (incomplete - full) / total:+.1f}" if total else "n/a"
        lines.append(f"| {model} | {total}/{len(pairs)} | {ratio(full, total)} | {ratio(incomplete, total)} "
                     f"| {delta} | {counts['complete only']} | {counts['incomplete only']} |")
    excluded = [row for row in rows if row[-1] == "unpaired"]
    if excluded:
        lines.extend(["", "## CVEs without two grades", "",
                      "| Model | CVE | Complete | Incomplete |", "|---|---|---|---|"])
        lines.extend("| " + " | ".join(row[:4]) + " |" for row in excluded)
    output.mkdir(parents=True, exist_ok=True)
    with (output / "pairs.csv").open("w", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream)
        writer.writerow(("model", "cve", "complete", "incomplete", "outcome"))
        writer.writerows(rows)
    (output / "summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"Wrote {output / 'summary.md'} and {output / 'pairs.csv'}")
