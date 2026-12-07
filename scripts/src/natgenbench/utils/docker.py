"""Docker operations that carry no benchmark-specific knowledge."""

from contextlib import contextmanager
import os
import uuid

from .process import CommandFailed, ConfigurationNeeded, command


DOCKER_DOWN_MARKERS = ("failed to connect to the docker API", "Error creating docker client")


def docker_down(message):
    return bool(message) and any(marker in message for marker in DOCKER_DOWN_MARKERS)


def docker_health(log):
    try:
        command(["docker", "info", "--format", "{{.ServerVersion}}"], log, 30)
    except CommandFailed as error:
        raise ConfigurationNeeded(f"Docker is unavailable: {error}") from error


def image_id(tag, log):
    return command(["docker", "image", "inspect", "--format", "{{.Id}}", tag], log, 30).decode().strip()


def pin_image(plan, tag, log, *, platform, pull_policy):
    """Tag a stable local image ID for a build plan or a referenced image."""
    platform_flags = ["--platform", platform] if platform else []
    if "image" in plan:
        image = plan["image"]
        if pull_policy == "always":
            command(["docker", "pull", *platform_flags, image], log, 1800)
        try:
            identifier = image_id(image, log)
        except CommandFailed:
            if pull_policy in {"always", "never"}:
                raise
            command(["docker", "pull", *platform_flags, image], log, 1800)
            identifier = image_id(image, log)
        command(["docker", "image", "tag", identifier, tag], log, 30)
        return identifier

    flags = [flag for key in plan["args"] for flag in ("--build-arg", key)]
    args = ["build", *platform_flags, "--tag", tag, "--file", plan["dockerfile"], *flags, plan["context"]]
    if "OPENROUTER_API_KEY" in plan["args"]:
        raise ConfigurationNeeded("Keep the OpenRouter key out of image build arguments")
    env = {**os.environ, **plan["args"]}
    command(["docker", *args], log, 1800, env=env)
    return image_id(tag, log)


@contextmanager
def managed_container(docker, image, entrypoint="/bin/true", argv=(), *, platform=None):
    """Create a locked-down container and always remove it afterwards."""
    name = f"natgen-{uuid.uuid4().hex}"
    platform_flags = ["--platform", platform] if platform else []
    docker(
        "create", "--name", name, "--network", "none", "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges", *platform_flags, "--entrypoint", entrypoint, image, *argv,
    )
    try:
        yield name
    finally:
        docker("rm", "-f", "-v", name, timeout=30)
