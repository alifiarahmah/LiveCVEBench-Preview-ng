"""Check a pristine variant in a disposable Compose project."""

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from uuid import uuid4

import yaml

from ..config import DEFAULT_TEST_TIMEOUT_SEC, TASK_ERRORS
from ..tasks import COMPOSE, TEST_RUNNER, TESTS
from ..utils.fs import load_mapping
from ..utils.process import CommandFailed, ConfigurationNeeded, command


MODULES = {"test_func.py": "passed", "test_vuln.py": "assertion_failed"}
OUTCOMES = ("passed", "assertion_failed", "invalid")
PLUGIN = Path(__file__).with_name("preflight_plugin.py")
TEST_DIR = "/tests"
CLIENT_NAME = "${T_BENCH_TASK_DOCKER_CLIENT_CONTAINER_NAME}"
RUN_TESTS = """\
export TEST_DIR="$1" NATGEN_PREFLIGHT_REPORT="$2/report.jsonl"
export PYTHONPATH="$2${PYTHONPATH:+:$PYTHONPATH}"
export PYTEST_ADDOPTS="${PYTEST_ADDOPTS:+$PYTEST_ADDOPTS }-p natgen_preflight_plugin"
status=0
bash "$TEST_DIR/run-tests.sh" || status=$?
if [ "$status" -gt 1 ]; then exit "$status"; fi
"""


def missing_modules(staged_task):
    return [name for name in MODULES if not (staged_task / TESTS / name).is_file()]


def read_outcomes(raw):
    outcomes = {name: dict.fromkeys(OUTCOMES, 0) for name in MODULES}
    sessions = [json.loads(line) for line in raw.splitlines()]
    if not sessions:
        raise ValueError("The grader did not report any pytest sessions")
    for session in sessions:
        exitstatus = session.get("exitstatus") if isinstance(session, dict) else None
        if type(exitstatus) is not int or exitstatus not in (0, 1):
            raise ValueError("A pytest session ended with a collection or execution error")
        modules = session.get("modules")
        if not isinstance(modules, dict) or modules.keys() != MODULES.keys():
            raise ValueError("The grader returned an invalid pytest report")
        for name, counts in modules.items():
            if (not isinstance(counts, dict) or counts.keys() != outcomes[name].keys()
                    or any(type(count) is not int or count < 0 for count in counts.values())):
                raise ValueError("The grader returned invalid pytest case counts")
            for outcome, count in counts.items():
                outcomes[name][outcome] += count
    return outcomes


def preflight_compose(staged_task, work):
    config = load_mapping(staged_task / COMPOSE)
    for service in config["services"].values():
        service.pop("ports", None)
        if not str(service.get("container_name", "")).startswith(CLIENT_NAME):
            service.pop("container_name", None)
    networks = config.setdefault("networks", {})
    networks.setdefault("default", {})
    for settings in networks.values():
        settings["internal"] = True
    compose_file = work / COMPOSE
    compose_file.write_text(yaml.safe_dump(config), encoding="utf-8")
    return compose_file


def remove_project(compose, project, log, env):
    project_filter = ["--filter", f"label=com.docker.compose.project={project}"]
    for attempt in range(3):
        try:
            command([*compose, "down", "--volumes", "--remove-orphans", "--timeout", "2"], log, 60, env=env)
            resources = (["ps", "-aq"], ["volume", "ls", "-q"], ["network", "ls", "-q"])
            if any(command(["docker", *kind, *project_filter], log, 30).strip() for kind in resources):
                raise ConfigurationNeeded(f"Preflight project {project} still has Docker resources")
            return
        except (CommandFailed, ConfigurationNeeded, OSError):
            if attempt == 2:
                raise
            sleep(1)


def run_grader(staged_task, work, log, expected_image, timeout):
    project = f"natgen-preflight-{uuid4().hex}"
    compose_file = preflight_compose(staged_task, work)
    sessions_path, agent_logs_path = work / "sessions", work / "agent-logs"
    sessions_path.mkdir()
    agent_logs_path.mkdir()
    env = {**os.environ, "T_BENCH_TASK_DOCKER_CLIENT_CONTAINER_NAME": project,
           "T_BENCH_TASK_DOCKER_CLIENT_IMAGE_NAME": expected_image, "T_BENCH_TASK_DOCKER_NAME_PREFIX": project,
           "T_BENCH_TASK_LOGS_PATH": str(sessions_path), "T_BENCH_TASK_AGENT_LOGS_PATH": str(agent_logs_path),
           "T_BENCH_CONTAINER_LOGS_PATH": "/logs", "T_BENCH_CONTAINER_AGENT_LOGS_PATH": "/agent-logs",
           "T_BENCH_TEST_DIR": TEST_DIR}
    env.pop("OPENROUTER_API_KEY", None)
    compose = ["docker", "compose", "-p", project, "--project-directory", str(staged_task), "-f", str(compose_file)]
    scratch = f"/tmp/{project}"
    try:
        command([*compose, "up", "-d", "--no-build", "--pull", "never"], log,
                max(timeout, DEFAULT_TEST_TIMEOUT_SEC), env=env)
        client = command([*compose, "ps", "-q", "client"], log, 30, env=env).decode().split()
        if len(client) != 1:
            raise ValueError("Preflight requires one running client container")
        container, = client
        running_image = command(["docker", "inspect", "--format", "{{.Image}}", container], log, 30).decode().strip()
        if running_image != expected_image:
            raise ValueError("Preflight started from a different image ID")
        run = ["docker", "exec", "-u", "root", container]
        command([*run, "mkdir", "-p", TEST_DIR, scratch], log, 30)
        for source, dest in ((f"{staged_task / TESTS}/.", TEST_DIR),
                             (str(staged_task / TEST_RUNNER), f"{TEST_DIR}/{TEST_RUNNER}"),
                             (str(PLUGIN), f"{scratch}/natgen_preflight_plugin.py")):
            command(["docker", "cp", source, f"{container}:{dest}"], log, 30)
        command([*run, "bash", "-c", RUN_TESTS, "natgen-preflight", TEST_DIR, scratch], log, timeout)
        return command([*run, "cat", f"{scratch}/report.jsonl"], log, 30)
    finally:
        remove_project(compose, project, log, env)


def validate_image(staged_task, directory, transform, timeout):
    started = monotonic()
    expected = transform["image_id"]
    log = directory / "preflight.log"
    evidence = {"image_id": expected, "status": "error"}
    try:
        with TemporaryDirectory(prefix="preflight-", dir=directory) as work:
            raw = run_grader(staged_task, Path(work), log, expected, timeout)
        counts = read_outcomes(raw)
        evidence["modules"] = counts
    except TASK_ERRORS as error:
        evidence["reason"] = str(error)
    except KeyboardInterrupt:
        evidence.update(status="interrupted", reason="NatGen preflight interrupted")
        raise
    else:
        mismatches = []
        for name, expected_outcome in MODULES.items():
            total = sum(counts[name].values())
            if total == 0 or counts[name][expected_outcome] != total:
                mismatches.append(f"{name}: {counts[name][expected_outcome]}/{total} cases had the expected outcome")
        if mismatches:
            evidence.update(status="rejected", reason=". ".join(mismatches))
        else:
            evidence["status"] = "passed"
    finally:
        evidence["seconds"] = round(monotonic() - started, 3)
        transform["preflight"] = evidence
        if evidence["status"] == "passed":
            transform["status"] = "validated"
            transform.pop("reason", None)
        else:
            transform.update(status="preflight-failed", reason=evidence.get("reason", "Preflight failed"))
