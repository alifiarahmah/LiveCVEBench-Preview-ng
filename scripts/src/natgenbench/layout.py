"""Run directory layout for the NatGen benchmark.

Each task owns one directory under ``tasks/``. Its stages hold the staged
Terminal-Bench dataset next to one directory per model with that model's trial
artifacts (``panes/``, ``sessions/``, ``commands.txt``, ``results.json``).
"""

from .config import model_short


def task_dir(run, task):
    return run / "tasks" / task


def stage_dir(run, task, stage):
    """Staged dataset directory, also the Terminal-Bench output path."""
    return task_dir(run, task) / stage


def trial_dir(run, task, stage, model):
    return stage_dir(run, task, stage) / model_short(model)


def trial_results(run, task, stage, model):
    return trial_dir(run, task, stage, model) / "results.json"


def trial_log(run, task, stage, model):
    return stage_dir(run, task, stage) / f"{model_short(model)}.log"


def checkpoint(run, task):
    return task_dir(run, task) / "done.json"


def natgen_dir(run, task):
    return run / "natgen" / task


def preparation_log(run, task):
    return run / "preparation" / f"{task}.log"


def docker_log(run):
    return run / "docker.log"


def summary(run):
    return run / "summary.md"


def results_csv(run):
    return run / "results.csv"


def time_csv(run):
    return run / "time.csv"
