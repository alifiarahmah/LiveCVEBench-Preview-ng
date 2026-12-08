"""Validate a task's Compose inputs and pin the images for one trial."""

from pathlib import Path

from ..utils.docker import pin_image
from ..utils.fs import load_mapping
from ..utils.process import ConfigurationNeeded
from .profiles import COMPOSE_FILES, describe_task, local_path, profile_for
from .. import layout
from ..config import LOG_MOUNTS, RUNTIME_FIELDS
from ..tasks import TEST_RUNNER, TESTS, verify_task_inputs


def compose_file(task, value, files, *, directory=False):
    path = local_path(task.path, value)
    relative = Path(value)
    if relative.is_absolute() or relative == Path(".") or ".." in relative.parts or task.path / relative != path:
        raise ConfigurationNeeded(f"Compose input must be a relative regular path inside the task: {value}")
    if relative == TEST_RUNNER or relative == TESTS or TESTS in relative.parents:
        raise ConfigurationNeeded(f"Keep grading inputs out of Compose runtime inputs: {value}")
    if path.is_file():
        files.add(relative)
    elif directory and path.is_dir():
        for entry in path.rglob("*"):
            if entry.is_symlink() or not (entry.is_file() or entry.is_dir()):
                raise ConfigurationNeeded(f"Invalid file in Compose mount: {entry.relative_to(task.path)}")
        files.add(relative)
    else:
        raise ConfigurationNeeded(f"Compose input is missing or has the wrong file type: {value}")


def compose_mount(task, mount, volumes, files):
    if mount in LOG_MOUNTS:
        return
    if isinstance(mount, str):
        fields = mount.split(":")
        if len(fields) == 1 and fields[0].startswith("/"):
            return  # Anonymous volume, allocated by Docker for each container.
        if len(fields) in (2, 3) and fields[0] in volumes:
            return
        if len(fields) == 3 and fields[0].startswith("./") and fields[2] == "ro":
            compose_file(task, fields[0], files, directory=True)
            return
    elif isinstance(mount, dict):
        kind = mount.get("type")
        source = mount.get("source")
        if kind == "tmpfs" or (kind == "volume" and (source is None or isinstance(source, str) and source in volumes)):
            return
        if kind == "bind" and mount.get("read_only") is True:
            options = mount.get("bind", {})
            if isinstance(options, dict) and options.keys() <= {"create_host_path"}:
                compose_file(task, source, files, directory=True)
                return
    raise ConfigurationNeeded("Use project-local volumes or read-only mounts from the task directory")


def compose_config(task):
    compose = next((task.path / name for name in COMPOSE_FILES if (task.path / name).is_file()), None)
    if compose is None:
        return {"services": {"client": {"command": ["sleep", "infinity"]}}}, set()

    config = load_mapping(compose)
    services = config.get("services")
    if not isinstance(services, dict) or "client" not in services:
        raise ConfigurationNeeded("Compose requires a Terminal-Bench client service")
    if any(key not in {"version", "name", "services", "volumes", "networks"} and not str(key).startswith("x-")
           for key in config):
        raise ConfigurationNeeded("Unsupported top-level Compose settings")

    staged = {"services": {}}
    files = set()
    if (task.path / ".env").exists():
        compose_file(task, ".env", files)
    for resource, driver in (("volumes", "local"), ("networks", "bridge")):
        if resource not in config:
            continue
        entries = config[resource]
        if not isinstance(entries, dict):
            raise ConfigurationNeeded(f"Compose {resource} must be a mapping")
        staged[resource] = {}
        for name, options in entries.items():
            if options is None:
                options = {}
            allowed = {"name", "external", "driver", "labels"}
            if resource == "networks":
                allowed |= {"internal", "attachable", "enable_ipv6", "ipam"}
            if (not isinstance(options, dict) or options.keys() - allowed or options.get("external")
                    or options.get("driver", driver) != driver):
                raise ConfigurationNeeded(f"Compose {resource} must be managed by the trial project: {name}")
            # Let Compose scope resource names to the Terminal-Bench trial.
            staged[resource][name] = {key: value for key, value in options.items() if key != "name"}

    for name, settings in services.items():
        if not isinstance(settings, dict) or settings.keys() - (RUNTIME_FIELDS | {"build", "image"}):
            raise ConfigurationNeeded(f"Service {name!r} contains unsupported Compose settings")
        runtime = {key: value for key, value in settings.items() if key in RUNTIME_FIELDS}
        mounts = runtime.get("volumes", [])
        if not isinstance(mounts, list):
            raise ConfigurationNeeded(f"Service {name!r} volumes must be a list")
        for mount in mounts:
            compose_mount(task, mount, staged.get("volumes", {}), files)
        if "env_file" in runtime:
            env_files = runtime["env_file"]
            for entry in env_files if isinstance(env_files, list) else [env_files]:
                compose_file(task, entry.get("path") if isinstance(entry, dict) else entry, files)
        staged["services"][name] = runtime
    return staged, files


def isolate_networks(config):
    networks = config.setdefault("networks", {})
    networks.setdefault("default", {})
    for settings in networks.values():
        settings["internal"] = True
    return config


def prepare_task(task, profiles, run, reserve_image):
    verify_task_inputs(task)
    compose, files = compose_config(task)
    isolate_networks(compose)
    raw = profiles.get(task.name)
    image_fields = {key: raw[key] for key in ("image", "service") if key in raw} if isinstance(raw, dict) else {}
    if image_fields.get("service", "client") != "client":
        raise ConfigurationNeeded("Select the client service")
    profile = profile_for({task.name: image_fields}, task.name)
    log = layout.preparation_log(run, task.name)
    for index, (name, runtime) in enumerate(compose["services"].items()):
        client = name == "client"
        plan = describe_task(task.path, {**(profile if client else {}), "service": name})
        service_tag = reserve_image("baseline" if client else f"service-{index}")
        service_id = pin_image(
            plan, service_tag, log, platform=runtime.get("platform"),
            pull_policy="never" if client and "image" in profile else runtime.get("pull_policy", "missing"),
        )
        runtime.update(image=service_tag, pull_policy="never")
        if client:
            task.baseline_image = service_tag
            task.baseline_id = service_id

    client = compose["services"]["client"]
    client.setdefault("environment", ["TEST_DIR=${T_BENCH_TEST_DIR}"])
    client["container_name"] = "${T_BENCH_TASK_DOCKER_CLIENT_CONTAINER_NAME}"
    mounts = client.setdefault("volumes", [])
    mounts.extend(mount for mount in LOG_MOUNTS if mount not in mounts)
    return compose, files
