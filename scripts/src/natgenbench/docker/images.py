"""Per-task image lifecycle: reserve tags, then remove them after the last trial."""

from contextlib import contextmanager
import json
import re
import sys
from time import sleep
from uuid import uuid4

from ..utils.docker import docker_down, docker_health, image_id, pin_image
from ..utils.fs import write_json_atomic
from ..utils.process import CommandFailed, ConfigurationNeeded, command

__all__ = [
    "docker_down", "docker_health", "image_id", "pin_image", "remove_task_images",
    "task_image_scope", "write_task_state",
]


def write_task_state(path, data):
    write_json_atomic(path, data)


def remove_task_images(journal, log, docker_prefix=""):
    try:
        tags = json.loads(journal.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return
    except (OSError, ValueError) as error:
        raise ConfigurationNeeded(f"Cannot read pending image tags in {journal}: {error}") from error

    repos = "|".join(re.escape(repo) for repo in dict.fromkeys((docker_prefix or "natgen-bench", "natgen-bench")))
    pattern = (
        rf"(?:{repos}):{re.escape(journal.parent.name)}-[0-9a-f]{{32}}-"
        r"(?:baseline|service-[0-9]+|natgen-base|transformed)"
    )
    if not isinstance(tags, list) or any(not isinstance(tag, str) or not re.fullmatch(pattern, tag) for tag in tags):
        raise ConfigurationNeeded(f"Invalid pending image tags in {journal}")

    failures = []
    for tag in reversed(tags):
        for attempt in range(2):
            try:
                command(["docker", "image", "rm", "--no-prune", tag], log, 30)
            except (CommandFailed, OSError) as error:
                if isinstance(error, CommandFailed) and "no such image" in error.detail.lower():
                    break
                detail = str(error)
            else:
                break
            if attempt == 0:
                sleep(1)
        else:
            failures.append(f"{tag} ({detail})")

    if failures:
        raise ConfigurationNeeded(
            f"Could not remove task images: {', '.join(failures)}. Pending tags: {journal}. Docker log: {log}"
        )
    try:
        journal.unlink(missing_ok=True)
    except OSError as error:
        raise ConfigurationNeeded(f"Cannot clear pending image tags in {journal}: {error}") from error


@contextmanager
def task_image_scope(state, log, docker_prefix=""):
    """Record task image tags before creation so cleanup can resume after an interruption."""
    journal = state / "pending-images.json"
    remove_task_images(journal, log, docker_prefix)
    prefix = f"{docker_prefix or 'natgen-bench'}:{state.name}-{uuid4().hex}"
    tags = []

    def reserve_image(role):
        tag = f"{prefix}-{role}"
        tags.append(tag)
        write_task_state(journal, tags)
        return tag

    task_failed = False
    try:
        yield reserve_image
    except BaseException:
        task_failed = True
        raise
    finally:
        try:
            remove_task_images(journal, log, docker_prefix)
        except ConfigurationNeeded as error:
            if not task_failed:
                raise
            print(f"Image cleanup failed: {error}", file=sys.stderr, flush=True)
