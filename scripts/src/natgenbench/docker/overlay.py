"""Build the overlay layer that carries transformed sources into a derived image."""

import difflib
import io
import json
import tarfile

from ..transform import detect_language, transform_file_with_reason
from .sources import report_file


INTERPRETED = {".js", ".mjs", ".cjs", ".php", ".py", ".rb"}


def build_overlay(directory, selected, seed, transforms, coverage):
    records = []
    diff = []
    rebuild_needed = False
    context = directory / "build"
    context.mkdir()
    with tarfile.open(context / "overlay.tar", mode="w") as overlay:
        for tree in selected:
            for rel, (mode, uid, gid) in sorted(tree.files.items()):
                path = tree.directory / rel
                destination = tree.root / rel
                attempts = {}
                transformed, record, reason = transform_file_with_reason(
                    path, detect_language(path), seed, transforms, attempts=attempts,
                )
                if record is None:
                    status = "unchanged" if reason == "no_applicable_edit" else "skipped"
                    report_file(coverage, destination, status, reason=reason, attempts=attempts)
                    continue
                if rel.suffix.lower() not in INTERPRETED or tree.has_build_markers:
                    rebuild_needed = True
                data = transformed.encode("utf-8")
                entry = tarfile.TarInfo(destination.relative_to("/").as_posix())
                entry.mode, entry.uid, entry.gid, entry.size = mode, uid, gid, len(data)
                overlay.addfile(entry, io.BytesIO(data))
                record["file"] = str(destination)
                records.append(record)
                report_file(coverage, destination, "changed", record["transformations"], attempts=attempts)
                diff.extend(difflib.unified_diff(
                    path.read_bytes().decode("utf-8").splitlines(keepends=True),
                    transformed.splitlines(keepends=True),
                    f"a{destination}", f"b{destination}",
                ))
    (directory / "changes.diff").write_bytes("".join(diff).encode("utf-8"))
    return records, context, rebuild_needed


def rebuild_instruction(profile):
    rebuild = profile.get("rebuild")
    if not rebuild:
        return ""
    if "rebuild_workdir" in profile:
        rebuild = [
            "/bin/sh", "-c", 'cd "$1" && shift && exec "$@"', "natgen",
            profile["rebuild_workdir"], *rebuild,
        ]
    return "RUN " + json.dumps(rebuild) + "\n"
