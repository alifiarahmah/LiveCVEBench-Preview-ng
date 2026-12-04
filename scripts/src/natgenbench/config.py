"""Shared configuration for the NatGen benchmark driver."""

from hashlib import sha256
from pathlib import Path
import re

import yaml

from .utils.process import CommandFailed, ConfigurationNeeded


ROOT = Path(__file__).resolve().parents[3]
FIXTURE = ROOT / "examples/natgen-bench"
TB_VERSION = "0.2.18"
OPENCODE_VERSION = "2.2.5"
NO_DESCRIPTION_SUFFIX = "-nodescription"
INCOMPLETE_DESCRIPTION_SUFFIX = "-incomplete"
DEFAULT_AGENT_TIMEOUT_SEC = 900
DEFAULT_TEST_TIMEOUT_SEC = 300
MODELS = {
    "gpt-6.1-sol": "openrouter/openai/gpt-6.1-sol",
    "deepseek-v4.1-flash": "openrouter/deepseek/deepseek-v4.1-flash",
}
OPENROUTER_MODEL = re.compile(
    r"[A-Za-z0-9_@~][A-Za-z0-9_.@~-]*/[A-Za-z0-9_@~][A-Za-z0-9_.@~-]*"
    r"(?::[A-Za-z0-9][A-Za-z0-9_.-]*)?"
)
RUNTIME_FIELDS = {
    "command", "entrypoint", "environment", "env_file", "user", "working_dir", "healthcheck", "init",
    "depends_on", "networks", "expose", "ports", "restart", "hostname", "domainname", "links",
    "platform", "pull_policy", "read_only", "stop_grace_period", "stop_signal", "tmpfs", "volumes",
    "container_name", "tty", "stdin_open", "shm_size", "devices", "cap_add",
}
GRADING_NOTE = (
    "Every task is graded by its own bundled tests through its run-tests.sh. "
    "For the CVE suites that runs tests/test_func.py and tests/test_vuln.py, "
    "so the vulnerability fix is graded alongside normal application behavior."
)
LOG_MOUNTS = [
    "${T_BENCH_TASK_LOGS_PATH}:${T_BENCH_CONTAINER_LOGS_PATH}",
    "${T_BENCH_TASK_AGENT_LOGS_PATH}:${T_BENCH_CONTAINER_AGENT_LOGS_PATH}",
]
COMPLETED = {"passed", "failed"}
COMPARISONS = {"validated": "validated", "built-unverified": "unverified"}
TASK_ERRORS = (ConfigurationNeeded, CommandFailed, OSError, ValueError, yaml.YAMLError)


def model_id(model):
    if model in MODELS:
        return MODELS[model]
    name = model
    if model.startswith("openrouter/") and model.count("/") == 2:
        name = model.removeprefix("openrouter/")
    if not OPENROUTER_MODEL.fullmatch(name):
        raise ValueError(f"Invalid model {model!r}. Use a built-in alias, owner/model, or openrouter/owner/model.")
    return f"openrouter/{name}"


def model_key(model):
    name = model_id(model)
    return next((alias for alias, model_name in MODELS.items() if model_name == name), name)


def model_short(model):
    """Return the directory-safe name of a model key or OpenRouter model ID."""
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", model):
        return model
    key = model_key(model)
    if key in MODELS:
        return key
    return f"model-{sha256(key.encode()).hexdigest()[:16]}"


def trial_run_id(model, docker_prefix=""):
    return f"{docker_prefix}_{model_short(model)}" if docker_prefix else model_short(model)
