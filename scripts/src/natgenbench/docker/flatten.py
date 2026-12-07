"""Flatten a local Linux Docker image without rebuilding its runtime configuration."""

import argparse
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from hashlib import file_digest, sha256
from io import BytesIO
import json
from pathlib import Path
import re
import sys
import tarfile
from tempfile import TemporaryDirectory, TemporaryFile
from uuid import uuid4

from ..utils.docker import managed_container
from ..utils.process import CommandFailed, ConfigurationNeeded, command


@dataclass(frozen=True)
class FlattenResult:
    source_id: str
    image: str
    image_id: str
    platform: str
    layer_count: int
    diff_id: str
    size: int
    volumes: tuple[str, ...]


def _inspect(image, docker, *, platform=None, missing_ok=False):
    flags = ["--platform", platform] if platform else []
    with TemporaryFile() as output:
        try:
            docker("image", "inspect", *flags, "--format", "{{json .}}", "--", image, stdout_file=output)
        except CommandFailed as error:
            if missing_ok and "no such image" in error.detail.lower():
                return None
            raise
        output.seek(0)
        return json.load(output)


def _image_config(source_id, platform, scratch, docker):
    saved = scratch / "source.tar"
    flags = ["--platform", platform] if platform else []
    try:
        with saved.open("wb") as output:
            docker("image", "save", *flags, "--", source_id, stdout_file=output)
        with tarfile.open(saved, "r:") as archive:
            with archive.extractfile("manifest.json") as manifest_file:
                manifest = json.load(manifest_file)
            if len(manifest) != 1:
                raise ConfigurationNeeded("Multiple source platforms are available. Select one with --platform.")
            with archive.extractfile(manifest[0]["Config"]) as config_file:
                return json.load(config_file)
    finally:
        saved.unlink(missing_ok=True)


def _platform(config):
    return "/".join(filter(None, (config["os"], config["architecture"], config.get("variant"))))


def _write_image_archive(path, rootfs, config, tag):
    with rootfs.open("rb") as stream:
        diff_id = "sha256:" + file_digest(stream, "sha256").hexdigest()
    with tarfile.open(rootfs, "r:") as filesystem:
        while (entry := filesystem.next()) is not None:
            if Path(entry.name).name.startswith(".wh."):
                raise ConfigurationNeeded(f"Export contains an ambiguous OCI whiteout path: {entry.name}")
            filesystem.members.clear()
    config = {
        key: value for key, value in config.items()
        if key not in {"history", "container", "container_config", "parent", "docker_version"}
    }
    config["created"] = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    config["rootfs"] = {"type": "layers", "diff_ids": [diff_id]}
    config_bytes = json.dumps(config, separators=(",", ":"), sort_keys=True).encode()
    config_name = sha256(config_bytes).hexdigest() + ".json"
    manifest = [{"Config": config_name, "RepoTags": [tag], "Layers": ["layer.tar"]}]
    with tarfile.open(path, "w") as archive:
        archive.add(rootfs, arcname="layer.tar", recursive=False)
        for name, content in ((config_name, config_bytes), ("manifest.json", json.dumps(manifest).encode())):
            member = tarfile.TarInfo(name)
            member.size = len(content)
            archive.addfile(member, BytesIO(content))
    return diff_id, config


def _verify(source, flattened, config, loaded_config):
    original = source["Config"]
    actual = flattened["Config"]
    differences = [
        f"Config.{field}" for field in sorted(original.keys() | actual.keys())
        if original.get(field) != actual.get(field)
    ]
    differences.extend(
        name for name in sorted(config.keys() | loaded_config.keys())
        if config.get(name) != loaded_config.get(name)
    )
    if flattened["RootFS"]["Layers"] != config["rootfs"]["diff_ids"]:
        differences.append("RootFS.Layers")
    if differences:
        raise ConfigurationNeeded(f"Flattened image differs in: {', '.join(differences)}")


def flatten_image(source_image: str, target_image: str, *, platform: str | None = None,
                  log: Path | None = None, timeout: int = 1800) -> FlattenResult:
    """Export a never-started container and install its filesystem as one local layer."""
    if not re.fullmatch(r"[a-z0-9][a-z0-9./:_-]*:[\w][\w.-]{0,127}", target_image, re.ASCII):
        raise ValueError("Target image must be a repository with an explicit tag")
    if re.fullmatch(r"sha256:[0-9a-f]{12,64}", target_image):
        raise ValueError("Target image must be a tag, not an image ID")
    if timeout <= 0:
        raise ValueError("Timeout must be positive")

    with TemporaryDirectory(prefix="natgen-flatten-") as directory:
        scratch = Path(directory)
        log_path = Path(log) if log is not None else scratch / "docker.log"

        def docker(*args, timeout=timeout, stdout_file=None):
            return command(["docker", *args], log_path, timeout, stdout_file=stdout_file)

        if _inspect(target_image, docker, missing_ok=True) is not None:
            raise ConfigurationNeeded(f"Target image already exists: {target_image}")
        source = _inspect(source_image, docker, platform=platform)
        if source["Os"] != "linux":
            raise ConfigurationNeeded(f"Flattening requires a Linux image, got {source['Os']}")
        source_id = source["Id"]
        config = _image_config(source_id, platform, scratch, docker)
        if (config["rootfs"].get("diff_ids") or []) != (source["RootFS"].get("Layers") or []):
            raise ConfigurationNeeded("Saved source layers differ from the inspected image")

        rootfs = scratch / "rootfs.tar"
        with managed_container(docker, source_id, platform=_platform(config)) as container:
            with rootfs.open("wb") as output:
                docker("export", container, stdout_file=output)

        archive = scratch / "flattened.tar"
        temporary_tag = f"natgen-flatten:{uuid4().hex}"
        diff_id, expected_config = _write_image_archive(archive, rootfs, config, temporary_tag)
        rootfs.unlink()
        try:
            docker("image", "load", "--input", str(archive))
            archive.unlink()
            flattened = _inspect(temporary_tag, docker)
            loaded_config = _image_config(flattened["Id"], None, scratch, docker)
            _verify(source, flattened, expected_config, loaded_config)
            if _inspect(target_image, docker, missing_ok=True) is not None:
                raise ConfigurationNeeded(f"Target image already exists: {target_image}")
            docker("image", "tag", flattened["Id"], target_image)
        finally:
            pending_error = sys.exc_info()[0] is not None
            try:
                if _inspect(temporary_tag, docker, missing_ok=True) is not None:
                    docker("image", "rm", "--no-prune", temporary_tag, timeout=30)
            except (CommandFailed, OSError) as error:
                if not pending_error:
                    raise
                print(f"Could not clean up {temporary_tag}: {error}", file=sys.stderr)

        return FlattenResult(
            source_id, target_image, flattened["Id"], _platform(config), len(flattened["RootFS"]["Layers"]),
            diff_id, flattened["Size"], tuple(sorted(source["Config"].get("Volumes") or {})),
        )


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="natgen_bench.py flatten", description="Flatten a local Linux Docker image into one filesystem layer.",
    )
    parser.add_argument("source_image", help="Local source image reference or ID")
    parser.add_argument("target_image", help="New local repository:tag")
    parser.add_argument("--platform", help="Source platform for a multi-platform local image")
    parser.add_argument("--log", type=Path, help="Docker command log")
    parser.add_argument("--timeout", type=int, default=1800, help="Seconds allowed per Docker command")
    args = parser.parse_args(argv)
    try:
        result = flatten_image(
            args.source_image, args.target_image, platform=args.platform, log=args.log, timeout=args.timeout,
        )
    except (CommandFailed, ConfigurationNeeded, KeyError, OSError, ValueError, tarfile.TarError) as error:
        print(f"Flattening failed: {error}", file=sys.stderr)
        return 1
    print(json.dumps(asdict(result), indent=2))
    return 0
