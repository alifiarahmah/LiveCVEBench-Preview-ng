"""Run directory layout for the NatGen benchmark.

Each task owns one directory at the run root holding its checkpoint and one
Terminal-Bench trial directory per stage and model. The staged datasets and the
Terminal-Bench scratch directory live under ``staging/`` and are removed once
the task finishes. The run root also carries the merged ``results.json``,
``run_metadata.json``, and ``run.log``.
"""

from .config import trial_run_id


def task_dir(run, task):
    return run / task


def staging_dir(run, task):
    return run / "staging" / task


def stage_dir(run, task, stage):
    """Staged dataset directory for one stage. Removed when the task finishes."""
    return staging_dir(run, task) / stage


def tb_scratch(run, task):
    """Terminal-Bench output path for one task's invocations."""
    return staging_dir(run, task) / "tb"


def stage_run_id(stage, model, docker_prefix=""):
    return f"{stage}-{trial_run_id(model, docker_prefix)}"


def trial_dir(run, task, stage, model, docker_prefix=""):
    return task_dir(run, task) / f"{task}.1-of-1.{stage_run_id(stage, model, docker_prefix)}"


def trial_results(run, task, stage, model, docker_prefix=""):
    return trial_dir(run, task, stage, model, docker_prefix) / "results.json"


def trial_metadata(run, task, stage, model, docker_prefix=""):
    return trial_dir(run, task, stage, model, docker_prefix) / "run_metadata.json"


def legacy_checkpoint(run, task):
    return run / "tasks" / task / "done.json"


def legacy_trial_results(run, task, stage, model, docker_prefix=""):
    return run / "tasks" / task / stage / trial_run_id(model, docker_prefix) / "results.json"


def legacy_trial_metadata(run, task, stage, model, docker_prefix=""):
    return run / "tasks" / task / stage / trial_run_id(model, docker_prefix) / "run_metadata.json"


def checkpoint(run, task):
    return task_dir(run, task) / "done.json"


def natgen_dir(run, task):
    return run / "natgen" / task


def preparation_log(run, task):
    return run / "preparation" / f"{task}.log"


def docker_log(run):
    return run / "docker.log"


def run_log(run):
    return run / "run.log"


def results_json(run):
    return run / "results.json"


def run_metadata(run):
    return run / "run_metadata.json"


def summary(run):
    return run / "summary.md"


def results_csv(run):
    return run / "results.csv"


def time_csv(run):
    return run / "time.csv"
