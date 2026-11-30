"""Read Terminal-Bench results and write the run's summary and CSV reports."""

import csv
import json

from .. import layout
from ..config import COMPARISONS, COMPLETED, FUNCTIONAL_GRADING_NOTE, MODELS
from ..tasks import NEEDS_REVIEW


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


def report_intro(tasks, interrupted):
    attempted = [task.transform for task in tasks if task.transform]
    hits = sum(t.get("variant_cache") == "hit" for t in attempted)
    built = sum(bool(t.get("image_id")) and t.get("variant_cache") != "hit" for t in attempted)
    admitted = sum(t.get("status") in COMPARISONS for t in attempted)
    lines = ["**Run interrupted. Results are partial.**", ""] if interrupted else []
    lines.extend([selection_summary(tasks), "",
                  f"Variants attempted: {len(attempted)}. Freshly built: {built}. Cache hits: {hits}. "
                  f"Rejected: {len(attempted) - admitted}. Admitted to TB: {admitted}.", ""])
    if any(task.review is not None for task in tasks):
        lines.extend([FUNCTIONAL_GRADING_NOTE, ""])
    return lines


def preparation_status(task):
    if task.review_error:
        return NEEDS_REVIEW
    if task.prepare_error:
        return "preparation-failed"
    return task.transform.get("status", "not_run")


def trial_reason(grade, error):
    if error and grade not in {"not_run", "interrupted"}:
        return error
    return grade.replace("_", " ")


def manifest_links(run, tasks):
    for task in tasks:
        manifest = layout.natgen_dir(run, task.name) / "manifest.json"
        if task.transform and manifest.is_file():
            yield f"- [{task.name} NatGen manifest]({relative_link(manifest, run)})"


def write_natgen_only_report(run, tasks, transformed, models=MODELS, *, interrupted=False):
    rows = []
    lines = [
        "# NatGen only",
        "",
        *report_intro(tasks, interrupted),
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
                reasons.append(f"NatGen {trial_reason(result, transformed[model].error)}")
            reason = " ".join(" / ".join(reasons).split()).replace("|", r"\|")
            rows.append({
                "task": task.name, "model": MODELS[model], "natgen": result,
                "natgen_status": preparation_status(task), "variant_cache": task.transform.get("variant_cache", ""),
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
    lines.extend(manifest_links(run, tasks))
    with layout.results_csv(run).open("w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    summary = "\n".join(lines) + "\n"
    layout.summary(run).write_text(summary, encoding="utf-8")
    print(f"\n{summary}\nSummary: {layout.summary(run)}\nCSV: {layout.results_csv(run)}", flush=True)


def write_reports(run, tasks, baseline, transformed, models=MODELS, natgen_only=False, *, interrupted=False):
    if natgen_only:
        return write_natgen_only_report(run, tasks, transformed, models, interrupted=interrupted)
    rows = []
    lines = [
        "# Baseline vs. NatGen",
        "",
        *report_intro(tasks, interrupted),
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
                    reasons.append(f"{stage} {trial_reason(grade, result.error)}")
            row = {
                "task": task.name, "model": MODELS[model], "baseline": original, "natgen": derived,
                "matched": comparison in {"validated", "unverified"}, "comparison": comparison,
                "baseline_image_id": task.baseline_id, "natgen_image_id": task.transform.get("image_id", ""),
                "natgen_status": status, "variant_cache": task.transform.get("variant_cache", ""), "reason": " / ".join(reasons),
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
    lines.extend(manifest_links(run, tasks))
    with layout.results_csv(run).open("w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    summary = "\n".join(lines) + "\n"
    layout.summary(run).write_text(summary, encoding="utf-8")
    print(f"\n{summary}\nSummary: {layout.summary(run)}\nCSV: {layout.results_csv(run)}", flush=True)
