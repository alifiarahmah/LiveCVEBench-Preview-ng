"""Shared constants for the NatGen benchmark driver."""

from pathlib import Path

import yaml

from .utils.process import CommandFailed, ConfigurationNeeded


ROOT = Path(__file__).resolve().parents[3]
FIXTURE = ROOT / "examples/natgen-bench"
TB_VERSION = "0.2.18"
OPENCODE_VERSION = "2.2.5"
DEFAULT_AGENT_TIMEOUT_SEC = 900
DEFAULT_TEST_TIMEOUT_SEC = 300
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
TASK_ERRORS = (ConfigurationNeeded, CommandFailed, OSError, ValueError, yaml.YAMLError)


def model_short(model):
    """Return the directory-safe name of a model key or OpenRouter model ID."""
    return model.rsplit("/", 1)[-1]


def trial_run_id(model, docker_prefix=""):
    return f"{docker_prefix}_{model_short(model)}" if docker_prefix else model_short(model)
